from __future__ import annotations

import array
import base64
import inspect
import json
import math
import queue
import threading
import time
import wave
from collections.abc import Sequence
from pathlib import Path
from shutil import which
from subprocess import SubprocessError, run
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from ..models import ASRResult
from .asr_context import ASRContextComposer
from .base import ASRProvider, ASRProviderCapabilities, _estimate_english_ratio

try:
    import numpy as _np
except ImportError:
    _np = None  # type: ignore[assignment]

TARGET_SAMPLE_RATE = 24000
DEFAULT_REALTIME_PATH = "/v1/realtime"
REALTIME_CHUNK_SIZE_SEC = 0.25

_SEND_QUEUE_MAX_FRAMES = 64
_PCM16_UPLOAD_CHUNK_SAMPLES = int(TARGET_SAMPLE_RATE * REALTIME_CHUNK_SIZE_SEC)
_MAX_PROMPT_CHARS = 2000
_MAX_ERROR_CHARS = 200
_CONNECT_HANDSHAKE_MAX_S = 15.0

_LANGUAGE_ALIASES = {
    "chinese": "zh",
    "zh-cn": "zh",
    "zh_cn": "zh",
    "english": "en",
    "en-us": "en",
    "en_us": "en",
}


class OpenAIRealtimeProtocolError(RuntimeError):
    """Protocol, handshake, or server error on an OpenAI Realtime ASR socket."""


def _truncate(text: str, limit: int = _MAX_ERROR_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _strip_userinfo_netloc(parsed: Any) -> str:
    try:
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{port}" if port is not None else host


def sanitize_ws_url(url: str) -> str:
    """Return URL without userinfo, query, or fragment for safe logs and errors."""
    parsed = urlparse(url)
    return urlunparse(parsed._replace(netloc=_strip_userinfo_netloc(parsed), query="", fragment=""))


def normalize_realtime_language(language: str | None) -> str | None:
    raw = str(language or "").strip()
    if not raw or raw.lower() in {"auto", "zhen", "detect"}:
        return None
    lowered = raw.lower()
    if lowered in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[lowered]
    return raw


def resolve_openai_realtime_url(endpoint: str, *, model_name: str = "") -> str:
    """Validate and normalize a ``ws(s)://`` endpoint to OpenAI Realtime transcription form."""
    raw = str(endpoint or "").strip()
    if not raw:
        raise ValueError("openai-realtime requires asr_realtime_endpoint (ws://host:port/v1/realtime)")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in {"ws", "wss"}:
        raise ValueError(f"openai-realtime endpoint must be ws(s)://, got scheme {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError(f"openai-realtime endpoint is missing host: {sanitize_ws_url(raw)!r}")
    _ = parsed.port  # validate port range 0..65535

    path = parsed.path if parsed.path and parsed.path != "/" else DEFAULT_REALTIME_PATH
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if "intent" not in params:
        params["intent"] = "transcription"
    model = str(model_name or "").strip()
    if model and "model" not in params:
        params["model"] = model
    query = urlencode(params)
    return urlunparse(parsed._replace(scheme=scheme, path=path, query=query, fragment=""))


def _downsample_to_mono_floats(raw: bytes, *, channels: int) -> list[float]:
    if not raw:
        return []
    frame_size = 4 * max(1, channels)
    usable = len(raw) - (len(raw) % frame_size)
    if usable <= 0:
        return []
    arr = array.array("f")
    arr.frombytes(raw[:usable])
    if channels == 1:
        return [0.0 if not math.isfinite(s) else max(-1.0, min(1.0, float(s))) for s in arr]
    out: list[float] = []
    inv = 1.0 / channels
    for idx in range(0, len(arr), channels):
        total = 0.0
        for ch in range(channels):
            val = float(arr[idx + ch])
            if math.isfinite(val):
                total += max(-1.0, min(1.0, val))
        out.append(max(-1.0, min(1.0, total * inv)))
    return out


def _downsample_to_mono_np(raw: bytes, *, channels: int) -> Any:
    assert _np is not None
    arr = _np.frombuffer(raw, dtype="<f4")
    if channels > 1:
        arr = arr.reshape(-1, channels)
    finite = _np.isfinite(arr)
    clamped = _np.where(finite, _np.clip(arr.astype(_np.float64), -1.0, 1.0), 0.0)
    if channels > 1:
        return _np.clip(clamped.sum(axis=1) * (1.0 / channels), -1.0, 1.0)
    return clamped


class StreamingPCM16Resampler:
    """Exact-ratio streaming float32-LE to mono PCM16-LE resampler."""

    def __init__(self, src_rate: int = 16000, dst_rate: int = TARGET_SAMPLE_RATE, channels: int = 1) -> None:
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError(f"sample rates must be positive, got {src_rate} -> {dst_rate}")
        if channels <= 0:
            raise ValueError(f"channels must be positive, got {channels}")
        self.src_rate = int(src_rate)
        self.dst_rate = int(dst_rate)
        self.channels = int(channels)
        self._frame_bytes = 4 * self.channels
        self._byte_tail = bytearray()

        gcd = math.gcd(self.src_rate, self.dst_rate)
        self._in_step = self.src_rate // gcd
        self._out_step = self.dst_rate // gcd
        self._buf: list[float] = []
        self._np_buf: Any = _np.empty(0, dtype=_np.float64) if _np is not None else None
        self._pos_num = 0
        self._flushed = False

    def push_f32le(self, raw: bytes) -> bytes:
        if not raw:
            return b""
        if self._byte_tail:
            data = bytes(self._byte_tail) + raw
            self._byte_tail.clear()
        else:
            data = raw
        rem_bytes = len(data) % self._frame_bytes
        if rem_bytes:
            self._byte_tail.extend(data[-rem_bytes:])
            data = data[:-rem_bytes]
        if not data:
            return b""
        if _np is not None:
            mono = _downsample_to_mono_np(data, channels=self.channels)
            return self._push_mono_np(mono)
        samples = _downsample_to_mono_floats(data, channels=self.channels)
        if not samples:
            return b""
        if self.src_rate == self.dst_rate:
            return self._floats_to_pcm16_bytes(samples)
        self._buf.extend(samples)
        return self._drain_interpolated(flush=False)

    def _push_mono_np(self, mono: Any) -> bytes:
        assert _np is not None
        if mono.size == 0:
            return b""
        if self.src_rate == self.dst_rate:
            return bytes(_np.clip(_np.rint(mono * 32767.0), -32768.0, 32767.0).astype("<i2").tobytes())
        self._np_buf = mono if self._np_buf.size == 0 else _np.concatenate((self._np_buf, mono))
        return self._drain_interpolated_np(flush=False)

    def flush(self) -> bytes:
        if self._flushed:
            return b""
        self._flushed = True
        self._byte_tail.clear()
        if _np is not None and self._np_buf is not None:
            if self._np_buf.size == 0:
                return b""
            if self.src_rate == self.dst_rate:
                data = bytes(_np.clip(_np.rint(self._np_buf * 32767.0), -32768.0, 32767.0).astype("<i2").tobytes())
                self._np_buf = _np.empty(0, dtype=_np.float64)
                return data
            return self._drain_interpolated_np(flush=True)
        if not self._buf:
            return b""
        if self.src_rate == self.dst_rate:
            data = self._floats_to_pcm16_bytes(self._buf)
            self._buf.clear()
            return data
        return self._drain_interpolated(flush=True)

    @staticmethod
    def _floats_to_pcm16_bytes(samples: Sequence[float]) -> bytes:
        pcm = array.array("h", (max(-32768, min(32767, int(round(s * 32767.0)))) for s in samples))
        return pcm.tobytes()

    def _drain_interpolated_np(self, *, flush: bool) -> bytes:
        assert _np is not None
        buf = self._np_buf
        n = int(buf.size)
        if n == 0:
            return b""
        out_step = self._out_step
        in_step = self._in_step
        limit_num = n * out_step if flush else (n - 1) * out_step
        if self._pos_num >= limit_num:
            if flush:
                self._np_buf = _np.empty(0, dtype=_np.float64)
                self._pos_num = 0
            return b""

        count = (limit_num - 1 - self._pos_num) // in_step + 1
        positions = self._pos_num + _np.arange(count, dtype=_np.int64) * in_step
        self._pos_num += count * in_step
        idx = positions // out_step
        rem = positions % out_step
        a = buf[idx]
        has_next = (rem != 0) & (idx + 1 < n)
        if _np.any(has_next):
            next_idx = _np.minimum(idx + 1, n - 1)
            b = buf[next_idx]
            vals = _np.where(has_next, a + (b - a) * (rem / float(out_step)), a)
        else:
            vals = a
        pcm = _np.clip(_np.rint(vals * 32767.0), -32768.0, 32767.0).astype("<i2")

        if flush:
            self._np_buf = _np.empty(0, dtype=_np.float64)
            self._pos_num = 0
        else:
            drop = self._pos_num // out_step
            if drop > 0:
                self._np_buf = _np.empty(0, dtype=_np.float64) if drop >= n else buf[drop:]
                self._pos_num -= drop * out_step
        return bytes(pcm.tobytes())

    def _drain_interpolated(self, *, flush: bool) -> bytes:
        n = len(self._buf)
        if n == 0:
            return b""
        out_step = self._out_step
        in_step = self._in_step
        limit_num = n * out_step if flush else (n - 1) * out_step
        emitted: list[int] = []

        while self._pos_num < limit_num:
            idx = self._pos_num // out_step
            rem = self._pos_num % out_step
            a = self._buf[idx]
            if rem == 0 or idx + 1 >= n:
                val = a
            else:
                b = self._buf[idx + 1]
                val = a + (b - a) * (rem / out_step)
            emitted.append(max(-32768, min(32767, int(round(val * 32767.0)))))
            self._pos_num += in_step

        if flush:
            self._buf.clear()
            self._pos_num = 0
        else:
            drop = self._pos_num // out_step
            if drop > 0:
                if drop >= n:
                    self._buf.clear()
                    self._pos_num -= drop * out_step
                else:
                    del self._buf[:drop]
                    self._pos_num -= drop * out_step

        if not emitted:
            return b""
        return array.array("h", emitted).tobytes()


def wav_file_to_pcm24k_mono(path: Path) -> bytes:
    """Decode any audio file into 24 kHz mono signed 16-bit little-endian PCM."""
    if not path.exists():
        raise FileNotFoundError(path)
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                if wf.getcomptype() == "NONE":
                    channels = wf.getnchannels()
                    sampwidth = wf.getsampwidth()
                    rate = wf.getframerate()
                    raw = wf.readframes(wf.getnframes())
                    if sampwidth == 2 and channels > 0 and rate > 0:
                        if _np is not None:
                            i16 = _np.frombuffer(raw, dtype="<i2")
                            usable = i16.size - (i16.size % channels)
                            if usable <= 0:
                                return b""
                            floats_np = i16[:usable].astype(_np.float64) / 32768.0
                            if channels > 1:
                                floats_np = _np.clip(
                                    floats_np.reshape(-1, channels).sum(axis=1) * (1.0 / channels),
                                    -1.0,
                                    1.0,
                                )
                            resampler = StreamingPCM16Resampler(
                                src_rate=rate, dst_rate=TARGET_SAMPLE_RATE, channels=1
                            )
                            return resampler._push_mono_np(floats_np) + resampler.flush()
                        samples_i16 = array.array("h")
                        samples_i16.frombytes(raw)
                        floats = array.array("f", (s / 32768.0 for s in samples_i16))
                        resampler = StreamingPCM16Resampler(
                            src_rate=rate, dst_rate=TARGET_SAMPLE_RATE, channels=channels
                        )
                        return resampler.push_f32le(floats.tobytes()) + resampler.flush()
        except (wave.Error, EOFError):
            pass

    ffmpeg_bin = which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError(f"ffmpeg is required to decode non-PCM16 audio file: {path}")
    try:
        proc = run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(path),
                "-ac",
                "1",
                "-ar",
                str(TARGET_SAMPLE_RATE),
                "-f",
                "s16le",
                "pipe:1",
            ],
            capture_output=True,
            check=True,
            timeout=120.0,
        )
    except (OSError, SubprocessError) as exc:
        raise RuntimeError(f"ffmpeg failed decoding {path}: {exc}") from exc
    return proc.stdout


def _extract_error_message(payload: dict[str, Any]) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code") or err.get("type") or str(err)
        return _truncate(str(msg))
    return _truncate(str(err or "server reported an error"))


class OpenAIRealtimeSession:
    """One manual-turn streaming transcription session over OpenAI Realtime WebSocket."""

    def __init__(
        self,
        *,
        ws_url: str,
        api_key: str | None = None,
        model_name: str = "qwen3-asr-1.7b",
        language: str = "",
        prompt: str = "",
        timeout_s: float = 30.0,
        input_sample_rate: int = 16000,
        input_channels: int = 1,
        ws_module: Any | None = None,
    ) -> None:
        if ws_module is None:
            try:
                import websocket as ws_module  # type: ignore[no-redef]
            except ImportError as exc:
                raise ImportError(
                    "websocket-client is required for openai-realtime. Install with: pip install websocket-client"
                ) from exc
        self._ws_module = ws_module
        self._ws_url = ws_url
        self._api_key = str(api_key or "").strip() or None
        self._model_name = str(model_name or "").strip() or "qwen3-asr-1.7b"
        self._language = normalize_realtime_language(language)
        self._prompt = str(prompt or "").strip()[:_MAX_PROMPT_CHARS]
        self._timeout_s = max(1.0, float(timeout_s))
        self._resampler = StreamingPCM16Resampler(
            src_rate=max(1, int(input_sample_rate)),
            dst_rate=TARGET_SAMPLE_RATE,
            channels=max(1, int(input_channels)),
        )

        self._ws: Any | None = None
        self._send_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=_SEND_QUEUE_MAX_FRAMES)
        self._lock = threading.Lock()
        self._admission_lock = threading.Lock()
        self._deltas: list[str] = []
        self._latest_text = ""
        self._completed_text: str | None = None
        self._completed_received = False
        self._detected_language: str | None = None
        self._error: str | None = None
        self._audio_bytes_sent = 0
        self._commit_sent = False
        self._commit_started_at = 0.0
        self._commit_latency_ms = 0.0
        self._started_at = 0.0
        self._closed = False
        self._finished = False
        self._cancelled = False
        self._final_result: ASRResult | None = None
        self._done = threading.Event()
        self._sender_thread: threading.Thread | None = None
        self._receiver_thread: threading.Thread | None = None

    def _safe_url(self) -> str:
        return sanitize_ws_url(self._ws_url)

    def start(self, *, cancel_event: threading.Event | None = None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("openai-realtime cancelled before connect")

        connect_timeout = min(_CONNECT_HANDSHAKE_MAX_S, self._timeout_s)
        connect_kwargs: dict[str, Any] = {"timeout": connect_timeout}
        if self._api_key:
            connect_kwargs["header"] = [f"Authorization: Bearer {self._api_key}"]

        try:
            create_sig = inspect.signature(self._ws_module.create_connection)
            if "header" in connect_kwargs and "header" not in create_sig.parameters and not any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in create_sig.parameters.values()
            ):
                connect_kwargs.pop("header", None)
        except (TypeError, ValueError):
            pass

        try:
            ws = self._ws_module.create_connection(self._ws_url, **connect_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise OpenAIRealtimeProtocolError(
                f"openai-realtime cannot connect to {self._safe_url()}: {type(exc).__name__}"
            ) from exc

        self._ws = ws
        self._started_at = time.perf_counter()
        try:
            created = self._recv_json_event(ws, expected="session.created")
            if self._detected_language is None:
                session_obj = created.get("session")
                if isinstance(session_obj, dict):
                    lang = session_obj.get("language")
                    if isinstance(lang, str) and lang.strip():
                        self._detected_language = lang.strip()

            transcription_cfg: dict[str, Any] = {"model": self._model_name}
            if self._language:
                transcription_cfg["language"] = self._language
            if self._prompt:
                transcription_cfg["prompt"] = self._prompt

            session_update = {
                "type": "session.update",
                "session": {
                    "type": "transcription",
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": TARGET_SAMPLE_RATE},
                            "transcription": transcription_cfg,
                            "turn_detection": None,
                        }
                    },
                },
            }
            ws.send(json.dumps(session_update, ensure_ascii=False))
            self._recv_json_event(ws, expected="session.updated")
        except Exception:
            self._force_close()
            raise

        self._receiver_thread = threading.Thread(
            target=self._receiver_loop, name="openai-realtime-recv", daemon=True
        )
        self._sender_thread = threading.Thread(
            target=self._sender_loop, name="openai-realtime-send", daemon=True
        )
        self._receiver_thread.start()
        self._sender_thread.start()

    def _recv_json_event(self, ws: Any, *, expected: str) -> dict[str, Any]:
        raw = ws.recv()
        if not raw:
            raise OpenAIRealtimeProtocolError(
                f"openai-realtime socket closed before {expected} from {self._safe_url()}"
            )
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise OpenAIRealtimeProtocolError(
                f"openai-realtime invalid JSON handshake frame from {self._safe_url()}"
            ) from exc
        if not isinstance(payload, dict):
            raise OpenAIRealtimeProtocolError(
                f"openai-realtime unexpected handshake frame type before {expected}"
            )
        evt_type = str(payload.get("type") or "")
        if evt_type == "error":
            raise OpenAIRealtimeProtocolError(
                f"openai-realtime handshake error: {_extract_error_message(payload)}"
            )
        if evt_type != expected:
            raise OpenAIRealtimeProtocolError(
                f"openai-realtime expected {expected}, got {evt_type!r}"
            )
        return payload

    def _enqueue(self, item: bytes | None, *, block: bool, timeout: float | None = None) -> None:
        if block:
            deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
            while True:
                self._check_error()
                if self._closed:
                    raise OpenAIRealtimeProtocolError("openai-realtime session is closed")
                wait_s = 0.05
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("openai-realtime send queue timed out")
                    wait_s = min(wait_s, remaining)
                try:
                    self._send_queue.put(item, block=True, timeout=wait_s)
                    return
                except queue.Full:
                    continue
        try:
            self._send_queue.put_nowait(item)
        except queue.Full:
            try:
                self._send_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._send_queue.put_nowait(item)
            except queue.Full:
                pass

    def push_audio(
        self, raw: bytes, *, block: bool = False, timeout_s: float | None = None
    ) -> dict[str, str]:
        self._check_error()
        if raw:
            pcm24 = self._resampler.push_f32le(raw)
            if pcm24:
                self.push_pcm16(pcm24, block=block, timeout_s=timeout_s)
        with self._lock:
            return {"text": self._latest_text}

    def push_pcm16(
        self, pcm24: bytes, *, block: bool = False, timeout_s: float | None = None
    ) -> dict[str, str]:
        self._check_error()
        if pcm24:
            with self._admission_lock:
                self._check_error()
                if self._closed or self._finished:
                    raise OpenAIRealtimeProtocolError("openai-realtime session is closed")
                self._audio_bytes_sent += len(pcm24)
                self._enqueue(pcm24, block=block, timeout=timeout_s)
        with self._lock:
            return {"text": self._latest_text}

    def _sender_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            while not self._closed:
                item = self._send_queue.get()
                if self._closed:
                    break
                if item is None:
                    self._commit_started_at = time.perf_counter()
                    self._commit_sent = True
                    ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                    break
                if item:
                    ws.send(
                        json.dumps(
                            {
                                "type": "input_audio_buffer.append",
                                "audio": base64.b64encode(item).decode("ascii"),
                            }
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            if not self._closed and not self._completed_received:
                self._set_error(f"openai-realtime send failed: {type(exc).__name__}")
            while True:
                try:
                    self._send_queue.get_nowait()
                except queue.Empty:
                    break

    def _receiver_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        if hasattr(ws, "settimeout"):
            try:
                ws.settimeout(0.5)
            except Exception:  # noqa: BLE001
                pass
        try:
            while not self._closed:
                try:
                    raw = ws.recv()
                except Exception as exc:  # noqa: BLE001
                    if "Timeout" in type(exc).__name__ or isinstance(exc, TimeoutError):
                        continue
                    if not self._closed and not self._completed_received:
                        self._set_error(f"openai-realtime receive failed: {type(exc).__name__}")
                    break
                if not raw:
                    if not self._closed and not self._completed_received:
                        self._set_error(
                            f"openai-realtime socket closed cleanly without completed transcript ({self._safe_url()})"
                        )
                    break
                try:
                    payload = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, dict):
                    self._handle_event(payload)
                if self._completed_received or self._error is not None:
                    break
        finally:
            self._done.set()

    def _handle_event(self, payload: dict[str, Any]) -> None:
        evt_type = str(payload.get("type") or "")
        if evt_type == "conversation.item.input_audio_transcription.delta":
            delta = str(payload.get("delta") or "")
            if delta:
                with self._lock:
                    self._deltas.append(delta)
                    self._latest_text = "".join(self._deltas)
            return
        if evt_type == "conversation.item.input_audio_transcription.completed":
            transcript = payload.get("transcript")
            with self._lock:
                self._completed_text = "" if transcript is None else str(transcript)
                self._latest_text = self._completed_text
                lang = payload.get("language") or payload.get("detected_language")
                if isinstance(lang, str) and lang.strip():
                    self._detected_language = lang.strip()
                if self._commit_started_at > 0.0:
                    self._commit_latency_ms = (time.perf_counter() - self._commit_started_at) * 1000.0
                self._completed_received = True
            self._done.set()
            return
        if evt_type == "conversation.item.input_audio_transcription.failed":
            self._set_error(f"openai-realtime transcription failed: {_extract_error_message(payload)}")
            return
        if evt_type == "error":
            self._set_error(f"openai-realtime error: {_extract_error_message(payload)}")

    def _set_error(self, message: str) -> None:
        with self._lock:
            if self._error is None:
                self._error = message
        self._done.set()

    def _check_error(self) -> None:
        with self._lock:
            cancelled = self._cancelled
            err = self._error
        if cancelled:
            raise RuntimeError("openai-realtime session was cancelled")
        if err is not None:
            raise OpenAIRealtimeProtocolError(err)

    def finish(self) -> ASRResult:
        with self._lock:
            if self._finished and self._final_result is not None:
                return self._final_result
            if self._cancelled:
                raise RuntimeError("openai-realtime session was cancelled")

        tail_pcm = self._resampler.flush()
        with self._admission_lock:
            self._check_error()
            if tail_pcm:
                self._audio_bytes_sent += len(tail_pcm)
                self._enqueue(tail_pcm, block=True, timeout=self._timeout_s)
            has_audio = self._audio_bytes_sent > 0
            if has_audio:
                self._enqueue(None, block=True, timeout=self._timeout_s)
            self._finished = True

        if not has_audio:
            self._force_close()
            result = ASRResult(
                text="",
                english_ratio=0.0,
                model_name=self._model_name,
                detected_language=self._detected_language or self._language,
                metadata={
                    "realtime": True,
                    "protocol": "openai-realtime",
                    "commit_latency_ms": 0.0,
                },
            )
            self._final_result = result
            return result

        deadline = time.monotonic() + self._timeout_s
        while not self._done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._force_close()
                raise TimeoutError(
                    f"openai-realtime finish timed out after {self._timeout_s:.1f}s ({self._safe_url()})"
                )
            self._done.wait(timeout=min(0.25, remaining))

        self._check_error()
        if not self._completed_received:
            self._force_close()
            raise OpenAIRealtimeProtocolError(
                f"openai-realtime closed without final transcription ({self._safe_url()})"
            )

        self._force_close()
        with self._lock:
            text = (self._completed_text or "").strip()
            detected_language = self._detected_language or self._language
            commit_latency_ms = self._commit_latency_ms

        result = ASRResult(
            text=text,
            english_ratio=_estimate_english_ratio(text),
            model_name=self._model_name,
            detected_language=detected_language,
            metadata={
                "realtime": True,
                "protocol": "openai-realtime",
                "commit_latency_ms": round(commit_latency_ms, 2),
                "audio_bytes_24k": self._audio_bytes_sent,
            },
        )
        self._final_result = result
        return result

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
        self._force_close()

    def _force_close(self) -> None:
        self._closed = True
        # Drain queued frames so any finish()/push_pcm16() blocked on put() unblocks immediately.
        while True:
            try:
                self._send_queue.get_nowait()
            except queue.Empty:
                break
        try:
            self._send_queue.put_nowait(None)
        except queue.Full:
            pass
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
            shutdown = getattr(ws, "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown()
                except Exception:  # noqa: BLE001
                    pass
        self._done.set()

    @property
    def elapsed_ms(self) -> float:
        if self._started_at <= 0.0:
            return 0.0
        return (time.perf_counter() - self._started_at) * 1000.0


class OpenAIRealtimeASRProvider(ASRProvider):
    """Streaming ASR provider over the OpenAI Realtime Transcription WebSocket protocol."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str | None = None,
        model_name: str = "qwen3-asr-1.7b",
        language: str = "",
        context: str = "",
        timeout_s: float = 30.0,
        input_sample_rate: int = 16000,
        input_channels: int = 1,
        ws_module: Any | None = None,
    ) -> None:
        self.model_name = str(model_name or "").strip() or "qwen3-asr-1.7b"
        self.raw_endpoint = str(endpoint or "").strip()
        self.endpoint = resolve_openai_realtime_url(self.raw_endpoint, model_name=self.model_name)
        self.api_key = str(api_key or "").strip() or None
        self.language = str(language or "").strip()
        self.context = str(context or "").strip()
        self.timeout_s = max(1.0, float(timeout_s))
        self.input_sample_rate = max(1, int(input_sample_rate))
        self.input_channels = max(1, int(input_channels))
        self._ws_module = ws_module
        self.realtime_chunk_size_sec = REALTIME_CHUNK_SIZE_SEC

    @property
    def provider_name(self) -> str:
        return "openai-realtime"

    @property
    def is_cloud(self) -> bool:
        return True

    @property
    def capabilities(self) -> ASRProviderCapabilities:
        return ASRProviderCapabilities(
            supports_hotwords=True,
            supports_context=True,
            supports_language_hint=True,
            supports_realtime=True,
        )

    def _compose_prompt(self, hotwords: Sequence[str]) -> str:
        return str(
            ASRContextComposer(
                self.context,
                max_hotwords=48,
            ).compose_text(list(hotwords))
        )[:_MAX_PROMPT_CHARS]

    def start_realtime_session(
        self,
        *,
        hotwords: list[str],
        prefix_context: str = "",
        cancel_event: threading.Event | None = None,
    ) -> OpenAIRealtimeSession:
        del prefix_context
        session = OpenAIRealtimeSession(
            ws_url=self.endpoint,
            api_key=self.api_key,
            model_name=self.model_name,
            language=self.language,
            prompt=self._compose_prompt(hotwords),
            timeout_s=self.timeout_s,
            input_sample_rate=self.input_sample_rate,
            input_channels=self.input_channels,
            ws_module=self._ws_module,
        )
        session.start(cancel_event=cancel_event)
        return session

    def transcribe_file(self, wav_path: Path, *, hotwords: list[str]) -> ASRResult:
        pcm24 = wav_file_to_pcm24k_mono(wav_path)
        session = self.start_realtime_session(hotwords=hotwords)
        try:
            duration_s = len(pcm24) / 2.0 / TARGET_SAMPLE_RATE
            deadline = time.monotonic() + duration_s + self.timeout_s
            frame_bytes = _PCM16_UPLOAD_CHUNK_SAMPLES * 2
            for offset in range(0, len(pcm24), frame_bytes):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"openai-realtime file feed exceeded its deadline ({duration_s:.1f}s + {self.timeout_s:.0f}s)"
                    )
                session.push_pcm16(
                    pcm24[offset : offset + frame_bytes],
                    block=True,
                    timeout_s=remaining,
                )
            return session.finish()
        except BaseException:
            session.cancel()
            raise
