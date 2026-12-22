"""Non-blocking start/stop sound cues for macOS (``wake-on.mp3`` / ``wake-off.mp3``).

Prefers native AppKit ``NSSound`` and falls back to non-blocking ``afplay`` with
automatic subprocess reaping so no zombie processes leak. Missing files,
non-macOS hosts, and playback errors degrade silently to ``False``.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from ..audio_feedback import default_sound_off_path, default_sound_on_path

logger = logging.getLogger(__name__)

SOUND_FILENAMES: dict[str, str] = {
    "on": "wake-on.mp3",
    "off": "wake-off.mp3",
}

_MAX_RETAINED_SOUNDS = 8


def resolve_cue_path(
    cue: str,
    *,
    custom_path: str | Path | None = None,
    legacy_beep_path: str | Path | None = None,
    bundle_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve ``wake-on.mp3`` / ``wake-off.mp3`` across config, ``.app`` bundle, and source tree."""
    if custom_path:
        candidate = Path(custom_path).expanduser()
        if candidate.is_file():
            return candidate
    if legacy_beep_path:
        legacy = Path(legacy_beep_path).expanduser()
        if legacy.is_file():
            return legacy

    filename = SOUND_FILENAMES.get(str(cue or "").strip().lower())
    if not filename:
        return None

    # 1. Packaged .app bundle: Contents/Resources/sounds/wake-{on,off}.mp3
    raw_bundle = str(bundle_path) if bundle_path is not None else os.environ.get("RECORDIAN_APP_BUNDLE", "")
    if raw_bundle:
        bundled = Path(raw_bundle) / "Contents" / "Resources" / "sounds" / filename
        if bundled.is_file():
            return bundled

    # 2. Explicit repo root override (tests / dev tools).
    if repo_root is not None:
        source = Path(repo_root) / "assets" / filename
        return source if source.is_file() else None

    # 3. Source checkout fallback (reuses Omarchy audio_feedback SSOT).
    fallback = default_sound_on_path() if cue == "on" else default_sound_off_path()
    if fallback.is_file():
        return fallback
    return None


class SoundPlayer:
    """Thread-safe, non-blocking macOS cue player with GC and zombie guards."""

    def __init__(self, *, appkit: Any = None, use_nssound: bool = True) -> None:
        self._appkit = appkit
        self._use_nssound = use_nssound
        self._lock = threading.Lock()
        self._retained_sounds: list[Any] = []
        self._active_procs: list[subprocess.Popen[Any]] = []

    def _reap_finished_unlocked(self) -> None:
        still_running: list[subprocess.Popen[Any]] = []
        for proc in self._active_procs:
            try:
                if proc.poll() is None:
                    still_running.append(proc)
            except Exception:  # noqa: BLE001
                continue
        self._active_procs = still_running

    def _try_nssound(self, path: Path) -> bool:
        if not self._use_nssound:
            return False
        appkit = self._appkit
        if appkit is None:
            try:
                import AppKit as appkit  # type: ignore[import-not-found,no-redef]
            except ImportError:
                return False
        ns_sound_cls = getattr(appkit, "NSSound", None)
        if ns_sound_cls is None:
            return False
        try:
            sound = ns_sound_cls.alloc().initWithContentsOfFile_byReference_(str(path), True)
            if sound is None:
                return False
            if not bool(sound.play()):
                return False
            with self._lock:
                # Drop sounds that already finished playing and bound memory.
                self._retained_sounds = [s for s in self._retained_sounds if _sound_playing(s)]
                self._retained_sounds.append(sound)
                if len(self._retained_sounds) > _MAX_RETAINED_SOUNDS:
                    self._retained_sounds = self._retained_sounds[-_MAX_RETAINED_SOUNDS:]
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("NSSound 播放提示音失败，回退 afplay：%s", exc)
            return False

    def _try_afplay(self, path: Path) -> bool:
        afplay = shutil.which("afplay")
        if not afplay:
            return False
        try:
            with self._lock:
                self._reap_finished_unlocked()
            proc = subprocess.Popen(
                [afplay, str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            with self._lock:
                self._active_procs.append(proc)

            def _reap() -> None:
                try:
                    proc.wait(timeout=10.0)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    with self._lock:
                        self._active_procs = [p for p in self._active_procs if p is not proc]

            threading.Thread(target=_reap, daemon=True, name="recordian-afplay-reaper").start()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("afplay 播放提示音失败：%s", exc)
            return False

    def play(
        self,
        cue: str,
        *,
        custom_path: str | Path | None = None,
        legacy_beep_path: str | Path | None = None,
        bundle_path: str | Path | None = None,
        repo_root: str | Path | None = None,
    ) -> bool:
        """Play *cue* (``"on"`` or ``"off"``) without blocking; returns ``False`` on skip/error."""
        if sys.platform != "darwin":
            return False
        path = resolve_cue_path(
            cue,
            custom_path=custom_path,
            legacy_beep_path=legacy_beep_path,
            bundle_path=bundle_path,
            repo_root=repo_root,
        )
        if path is None:
            return False
        if self._try_nssound(path):
            return True
        return self._try_afplay(path)

    def close(self) -> None:
        with self._lock:
            procs = list(self._active_procs)
            self._active_procs.clear()
            self._retained_sounds.clear()
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=0.5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:  # noqa: BLE001
                    pass


def _sound_playing(sound: Any) -> bool:
    is_playing = getattr(sound, "isPlaying", None)
    if callable(is_playing):
        try:
            return bool(is_playing())
        except Exception:  # noqa: BLE001
            return False
    return False
