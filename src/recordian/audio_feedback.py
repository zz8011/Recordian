from __future__ import annotations

import http.client
import json
import math
import os
import queue
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
import wave
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from shutil import which
from typing import Any

from .lexicon.privacy import endpoint_locality


def default_beep_path() -> Path:
    project_root = Path(__file__).parent.parent.parent
    return project_root / "assets" / "wake-beep.wav"


def default_sound_on_path() -> Path:
    project_root = Path(__file__).parent.parent.parent
    return project_root / "assets" / "wake-on.mp3"


def default_sound_off_path() -> Path:
    project_root = Path(__file__).parent.parent.parent
    return project_root / "assets" / "wake-off.mp3"


def resolve_beep_path(custom_path: str | Path | None) -> Path | None:
    if custom_path:
        path = Path(custom_path).expanduser()
        if path.exists():
            return path
    fallback = default_beep_path()
    if fallback.exists():
        return fallback
    return None


def resolve_sound_path(
    *,
    cue: str,
    custom_path: str | Path | None = None,
    legacy_beep_path: str | Path | None = None,
) -> Path | None:
    if custom_path:
        path = Path(custom_path).expanduser()
        if path.exists():
            return path

    if legacy_beep_path:
        legacy = Path(legacy_beep_path).expanduser()
        if legacy.exists():
            return legacy

    if cue == "on":
        fallback = default_sound_on_path()
    elif cue == "off":
        fallback = default_sound_off_path()
    else:
        fallback = default_beep_path()

    if fallback.exists():
        return fallback
    return None


def _play_with_external_player(path: Path) -> bool:
    candidates: list[list[str]] = []
    if which("ffplay"):
        candidates.append(["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)])
    if which("paplay"):
        candidates.append(["paplay", str(path)])
    if which("mpg123"):
        candidates.append(["mpg123", "-q", str(path)])

    for cmd in candidates:
        try:
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            continue
    return False


def _play_wav_nonblocking(path: Path) -> bool:
    try:
        import numpy as np
        import sounddevice as sd
    except Exception:
        return False

    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sample_rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
    except Exception:
        return False

    if sampwidth != 2 or channels < 1:
        return False

    data = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)

    try:
        sd.play(data, sample_rate, blocking=False)
        return True
    except Exception:
        return False


def play_sound(
    *,
    cue: str,
    custom_path: str | Path | None = None,
    legacy_beep_path: str | Path | None = None,
) -> bool:
    path = resolve_sound_path(cue=cue, custom_path=custom_path, legacy_beep_path=legacy_beep_path)
    if path is None:
        return False

    if path.suffix.lower() == ".wav":
        # WAV 优先使用内置播放，延迟更低。
        try:
            import numpy as np  # noqa: F401
            import sounddevice as sd  # noqa: F401

            return _play_wav_nonblocking(path)
        except Exception:
            pass

    return _play_with_external_player(path)


# ---------------------------------------------------------------------------
# OpenAI-compatible HTTP TTS client & PipeWire pw-play with millisecond barge-in
# ---------------------------------------------------------------------------

DEFAULT_TTS_ENDPOINT = "http://127.0.0.1:8080/v1/audio/speech"
DEFAULT_TTS_MODEL = "local-tts"
DEFAULT_TTS_VOICE = ""
FORBIDDEN_DEFAULT_VOICES = frozenset({"", "alloy"})
_ALLOWED_LOCAL_LOCALITIES = frozenset({"local", "lan_or_tailnet"})
MAX_TTS_RESPONSE_BYTES = 32 * 1024 * 1024
_MAX_INTERRUPTED_PIDS = 128
_CONNECT_TIMEOUT_CAP_S = 3.0


def _assert_tts_endpoint_local(endpoint: str) -> None:
    raw = str(endpoint or "").strip()
    if not raw:
        raise ValueError("TTS endpoint must not be empty")
    locality = endpoint_locality(raw)
    if locality not in _ALLOWED_LOCAL_LOCALITIES:
        raise ValueError(
            f"TTS endpoint locality {locality!r} is forbidden when require_local_endpoint is enabled"
        )


@dataclass(frozen=True, slots=True)
class TTSConfig:
    """Configuration for OpenAI-compatible HTTP TTS."""

    endpoint: str = DEFAULT_TTS_ENDPOINT
    model: str = DEFAULT_TTS_MODEL
    voice: str = DEFAULT_TTS_VOICE
    response_format: str = "wav"
    timeout_s: float = 30.0
    player_cmd: str = "pw-play"
    require_local_endpoint: bool = False

    def __post_init__(self) -> None:
        voice = str(self.voice or "").strip()
        if voice.lower() in FORBIDDEN_DEFAULT_VOICES:
            raise ValueError(
                "TTS voice must be explicitly configured (via RECORDIAN_TTS_VOICE or TTSConfig.voice); "
                f"got forbidden/empty voice {self.voice!r}"
            )
        if not str(self.endpoint or "").strip():
            raise ValueError("TTS endpoint must not be empty")
        if self.require_local_endpoint:
            _assert_tts_endpoint_local(self.endpoint)
        if self.timeout_s <= 0 or not math.isfinite(self.timeout_s):
            raise ValueError("TTS timeout_s must be positive and finite")

    @classmethod
    def from_env(cls, **overrides: Any) -> TTSConfig:
        """Build TTS configuration from ``RECORDIAN_TTS_*`` environment variables."""
        raw_req_local = os.environ.get("RECORDIAN_TTS_REQUIRE_LOCAL", "").strip().lower()
        defaults: dict[str, Any] = {
            "endpoint": os.environ.get("RECORDIAN_TTS_ENDPOINT", DEFAULT_TTS_ENDPOINT).strip() or DEFAULT_TTS_ENDPOINT,
            "model": os.environ.get("RECORDIAN_TTS_MODEL", DEFAULT_TTS_MODEL).strip() or DEFAULT_TTS_MODEL,
            "voice": os.environ.get("RECORDIAN_TTS_VOICE", DEFAULT_TTS_VOICE).strip(),
            "response_format": os.environ.get("RECORDIAN_TTS_RESPONSE_FORMAT", "wav").strip().lower() or "wav",
            "player_cmd": os.environ.get("RECORDIAN_TTS_PLAYER_CMD", "pw-play").strip() or "pw-play",
            "require_local_endpoint": raw_req_local in {"1", "true", "yes", "on"},
        }
        defaults.update(overrides)
        return cls(**defaults)


def build_tts_payload(text: str, config: TTSConfig) -> dict[str, Any]:
    """Build OpenAI-compatible ``/v1/audio/speech`` JSON request body."""
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("TTS text must not be empty")
    voice = str(config.voice or "").strip()
    if voice.lower() in FORBIDDEN_DEFAULT_VOICES:
        raise ValueError(f"forbidden TTS voice: {config.voice!r}")
    return {
        "model": config.model,
        "input": cleaned,
        "voice": voice,
        "response_format": config.response_format,
    }


def _open_http_connection(parsed: urllib.parse.SplitResult, timeout_s: float) -> http.client.HTTPConnection:
    host = parsed.hostname
    if not host:
        raise ValueError(f"invalid TTS endpoint URL: {parsed.geturl()!r}")
    if parsed.scheme == "https":
        port = parsed.port or 443
        return http.client.HTTPSConnection(host, port, timeout=timeout_s)
    if parsed.scheme == "http":
        port = parsed.port or 80
        return http.client.HTTPConnection(host, port, timeout=timeout_s)
    raise ValueError(f"unsupported TTS endpoint scheme: {parsed.scheme!r}")


def _strip_or_validate_wav(audio_bytes: bytes) -> bytes:
    """Validate WAV header so corrupt error payloads never hit ``pw-play``."""
    if len(audio_bytes) < 12 or audio_bytes[:4] != b"RIFF" or audio_bytes[8:12] != b"WAVE":
        raise ValueError("TTS response is not valid WAV audio")
    return audio_bytes


def _shutdown_and_close_socket(sock: socket.socket | None) -> None:
    if sock is None:
        return
    # shutdown(SHUT_RDWR) immediately wakes a thread blocked in connect()/recv() on Linux;
    # close() alone can wait until the peer finishes or the socket timeout expires.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


class HttpTTSPlayer:
    """Async serial HTTP TTS player using ``pw-play`` with millisecond barge-in.

    ``interrupt()`` immediately bumps the generation counter, drops queued
    utterances, closes any in-flight or connecting HTTP socket, and sends
    ``SIGTERM`` (escalating to ``SIGKILL``) to the active ``pw-play`` subprocess.
    """

    def __init__(self, config: TTSConfig | None = None, *, popen_fn: Any | None = None) -> None:
        self.config = config if config is not None else TTSConfig.from_env()
        self._popen = popen_fn or subprocess.Popen
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[int, str]] = queue.Queue()
        self._generation = 0
        self._active_conn: http.client.HTTPConnection | None = None
        self._active_socket: socket.socket | None = None
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._closed = False
        self._worker: threading.Thread | None = None
        self.last_interrupt_reason = ""
        self.last_error = ""
        self._interrupted_pids: deque[int] = deque(maxlen=_MAX_INTERRUPTED_PIDS)

    @property
    def interrupted_pids(self) -> list[int]:
        with self._lock:
            return list(self._interrupted_pids)

    def _record_interrupted_pid(self, pid: Any) -> None:
        if isinstance(pid, int):
            with self._lock:
                self._interrupted_pids.append(pid)

    def _terminate_proc(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.poll() is None:
                self._record_interrupted_pid(getattr(proc, "pid", None))
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=0.5)
        except (OSError, ProcessLookupError, subprocess.SubprocessError):
            pass

    def _drain_queue_unlocked(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("HttpTTSPlayer is closed")
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._run_loop,
                    daemon=True,
                    name="recordian-http-tts",
                )
                self._worker.start()

    def _connect_tracked(
        self,
        parsed: urllib.parse.SplitResult,
        timeout_s: float,
        generation: int | None,
    ) -> http.client.HTTPConnection:
        host = parsed.hostname
        if not host:
            raise ValueError(f"invalid TTS endpoint URL: {parsed.geturl()!r}")
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"unsupported TTS endpoint scheme: {parsed.scheme!r}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            raise OSError(f"failed to resolve TTS host: {host}")

        connect_timeout = min(timeout_s, _CONNECT_TIMEOUT_CAP_S)
        last_err: OSError | None = None
        for af, socktype, proto, _, sa in infos:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(connect_timeout)
            with self._lock:
                if self._closed or (generation is not None and generation != self._generation):
                    sock.close()
                    raise InterruptedError("tts_cancelled_before_connect")
                self._active_socket = sock
            try:
                sock.connect(sa)
                sock.settimeout(timeout_s)
                if parsed.scheme == "https":
                    ctx = ssl.create_default_context()
                    wrapped = ctx.wrap_socket(sock, server_hostname=host)
                    with self._lock:
                        if self._closed or (generation is not None and generation != self._generation):
                            _shutdown_and_close_socket(wrapped)
                            raise InterruptedError("tts_cancelled_during_tls")
                        self._active_socket = wrapped
                    sock = wrapped
                conn = _open_http_connection(parsed, timeout_s)
                conn.sock = sock
                with self._lock:
                    if self._closed or (generation is not None and generation != self._generation):
                        _shutdown_and_close_socket(sock)
                        conn.close()
                        raise InterruptedError("tts_cancelled_after_connect")
                    self._active_conn = conn
                return conn
            except OSError as exc:
                last_err = exc
                with self._lock:
                    if self._active_socket is sock:
                        self._active_socket = None
                    if generation is not None and generation != self._generation:
                        _shutdown_and_close_socket(sock)
                        raise InterruptedError("tts_cancelled_during_connect") from exc
                _shutdown_and_close_socket(sock)
        raise last_err or OSError(f"could not connect to TTS endpoint {host}:{port}")

    def synthesize(
        self,
        text: str,
        *,
        generation: int | None = None,
        require_local: bool | None = None,
    ) -> bytes:
        """Fetch audio bytes from ``/v1/audio/speech``, abortable even during TCP connect.

        Uses direct ``socket.socket`` connections (never ``urllib``), so ambient
        ``HTTP_PROXY`` / ``HTTPS_PROXY`` / ``ALL_PROXY`` env vars are bypassed.
        """
        must_be_local = self.config.require_local_endpoint if require_local is None else (
            self.config.require_local_endpoint or require_local
        )
        if must_be_local:
            _assert_tts_endpoint_local(self.config.endpoint)
        payload = json.dumps(build_tts_payload(text, self.config), ensure_ascii=False).encode("utf-8")
        parsed = urllib.parse.urlsplit(self.config.endpoint)
        path = parsed.path or "/v1/audio/speech"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        conn = self._connect_tracked(parsed, self.config.timeout_s, generation)
        fmt = self.config.response_format.strip().lower()
        accept = "audio/wav" if fmt == "wav" else "*/*"
        try:
            conn.request(
                "POST",
                path,
                body=payload,
                headers={"Content-Type": "application/json", "Accept": accept},
            )
            resp = conn.getresponse()
            body = resp.read(MAX_TTS_RESPONSE_BYTES + 1)
            if len(body) > MAX_TTS_RESPONSE_BYTES:
                raise RuntimeError(f"TTS response exceeded {MAX_TTS_RESPONSE_BYTES} byte limit")
            if resp.status >= 400:
                detail = body[:300].decode("utf-8", errors="replace")
                raise RuntimeError(f"TTS HTTP {resp.status}: {detail}")
            if fmt == "wav":
                return _strip_or_validate_wav(body)
            if not body:
                raise ValueError("TTS response returned empty audio")
            return body
        finally:
            sock: socket.socket | None = None
            with self._lock:
                if self._active_conn is conn:
                    self._active_conn = None
                if self._active_socket is getattr(conn, "sock", None):
                    sock = self._active_socket
                    self._active_socket = None
            _shutdown_and_close_socket(sock)
            try:
                conn.close()
            except OSError:
                pass

    def enqueue(self, text: str, *, require_local: bool = False) -> int:
        """Queue text for serial non-overlapping playback. Returns generation."""
        if require_local or self.config.require_local_endpoint:
            _assert_tts_endpoint_local(self.config.endpoint)
        cleaned = str(text or "").strip()
        if not cleaned:
            with self._lock:
                if self._closed:
                    raise RuntimeError("HttpTTSPlayer is closed")
                return self._generation
        self._ensure_worker()
        with self._lock:
            if self._closed:
                raise RuntimeError("HttpTTSPlayer is closed")
            gen = self._generation
            self._queue.put((gen, cleaned))
            return gen

    def speak(self, text: str, *, interrupt_existing: bool = True, require_local: bool = False) -> int:
        """Speak text immediately, atomically barging in over prior speech when requested."""
        if require_local or self.config.require_local_endpoint:
            _assert_tts_endpoint_local(self.config.endpoint)
        cleaned = str(text or "").strip()
        if not interrupt_existing:
            return self.enqueue(cleaned, require_local=require_local)
        if not cleaned:
            with self._lock:
                if self._closed:
                    raise RuntimeError("HttpTTSPlayer is closed")
                return self._generation
        self._ensure_worker()
        with self._lock:
            if self._closed:
                raise RuntimeError("HttpTTSPlayer is closed")
            self._generation += 1
            gen = self._generation
            self.last_interrupt_reason = "superseded"
            conn = self._active_conn
            self._active_conn = None
            sock = self._active_socket
            self._active_socket = None
            proc = self._active_proc
            self._active_proc = None
            self._drain_queue_unlocked()
            self._queue.put((gen, cleaned))
        self._abort_active_resources(conn, sock, proc)
        return gen

    def _abort_active_resources(
        self,
        conn: http.client.HTTPConnection | None,
        sock: socket.socket | None,
        proc: subprocess.Popen[bytes] | None,
    ) -> None:
        conn_sock = getattr(conn, "sock", None) if conn is not None else None
        _shutdown_and_close_socket(sock)
        if conn_sock is not None and conn_sock is not sock:
            _shutdown_and_close_socket(conn_sock)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        if proc is not None:
            self._terminate_proc(proc)

    def interrupt(self, *, reason: str = "barge_in") -> float:
        """Cancel pending speech, close in-flight/connecting HTTP, and SIGTERM ``pw-play``."""
        started = time.perf_counter()
        with self._lock:
            self._generation += 1
            self.last_interrupt_reason = reason
            conn = self._active_conn
            self._active_conn = None
            sock = self._active_socket
            self._active_socket = None
            proc = self._active_proc
            self._active_proc = None
            self._drain_queue_unlocked()
        self._abort_active_resources(conn, sock, proc)
        return (time.perf_counter() - started) * 1000.0

    def _play_wav_bytes(self, wav_bytes: bytes, generation: int) -> None:
        player = self.config.player_cmd
        if self._popen is subprocess.Popen and which(player) is None:
            raise FileNotFoundError(f"audio player not found: {player}")
        with self._lock:
            if self._closed or generation != self._generation:
                return
        # Spawn outside the global lock so interrupt()/speak() never block on fork/exec.
        proc = self._popen(
            [player, "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stale = False
        with self._lock:
            if self._closed or generation != self._generation:
                stale = True
            else:
                self._active_proc = proc
        if stale:
            self._terminate_proc(proc)
            return
        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.write(wav_bytes)
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
            try:
                proc.wait(timeout=max(5.0, self.config.timeout_s))
            except subprocess.TimeoutExpired:
                # Always reap timed-out player subprocesses to avoid orphan leaks.
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                raise
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def _run_loop(self) -> None:
        while True:
            with self._lock:
                if self._closed:
                    break
            try:
                gen, text = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            with self._lock:
                if self._closed or gen != self._generation:
                    continue
            try:
                wav_bytes = self.synthesize(text, generation=gen)
                with self._lock:
                    if self._closed or gen != self._generation:
                        continue
                self._play_wav_bytes(wav_bytes, gen)
            except InterruptedError:
                continue
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    if gen == self._generation:
                        self.last_error = str(exc)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.interrupt(reason="close")

