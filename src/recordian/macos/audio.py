"""AVFoundation capture through ffmpeg: 16 kHz mono s16le, default mic or a chosen device index."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

BACKEND = "avfoundation"
DEFAULT_INPUT = ":0"  # avfoundation index 0 is always the system default input.

# LaunchServices GUI launches start with PATH=/usr/bin:/bin:/usr/sbin:/sbin, so
# shutil.which("ffmpeg") misses Homebrew. These absolute fallbacks are the single
# deterministic ffmpeg-resolution authority for the macOS backend.
FFMPEG_FALLBACK_CANDIDATES = ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg")

_NO_FFMPEG = (
    "未找到 ffmpeg 可执行文件：请先安装 Homebrew 版 ffmpeg（brew install ffmpeg），"
    "并确认 /opt/homebrew/bin/ffmpeg 存在且可执行"
)

_NO_MIC = (
    "未检测到麦克风设备：请连接麦克风，或在「系统设置 → 声音 → 输入」中选择输入设备后重试"
)


def resolve_ffmpeg_binary() -> str | None:
    """Locate an executable ffmpeg under the current PATH, then Homebrew absolute paths.

    Returns ``None`` (never a guess) when no executable ffmpeg exists; callers must
    surface the distinct 「未找到 ffmpeg」 error instead of conflating it with no mic.
    """
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in FFMPEG_FALLBACK_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def parse_avfoundation_devices(output: str) -> list[tuple[int, str]]:
    """Return ``(index, name)`` for every audio device listed by ``-list_devices true``."""
    devices: list[tuple[int, str]] = []
    in_audio = False
    for line in output.splitlines():
        lowered = line.lower()
        if "video devices:" in lowered:
            in_audio = False
            continue
        if "audio devices:" in lowered:
            in_audio = True
            continue
        match = re.search(r"\[(\d+)\]\s*(.+?)\s*\[uid:", line)
        if in_audio and match:
            devices.append((int(match.group(1)), match.group(2)))
    return devices


def list_audio_devices(ffmpeg_bin: str) -> list[tuple[int, str]]:
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return parse_avfoundation_devices(f"{proc.stdout}\n{proc.stderr}")


def resolve_input_device(input_device: object) -> str:
    """``default``/empty → system default; ``N`` or ``:N`` → that avfoundation audio index."""
    raw = str(input_device or "").strip()
    if not raw or raw == "default":
        return DEFAULT_INPUT
    if raw.startswith(":"):
        raw = raw[1:]
    if not raw.isdigit():
        raise RuntimeError(
            f"无效的 macOS 输入设备 {input_device!r}：请使用设备序号（如 0 或 :0），可用设备见 `recordian-macos check`"
        )
    return f":{int(raw)}"


def build_avfoundation_record_cmd(
    *,
    ffmpeg_bin: str,
    output_path: Path,
    duration_s: float | None,
    sample_rate: int,
    channels: int,
    input_device: object,
    record_format: str,
    enable_monitor: bool = False,
) -> list[str]:
    base = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-fflags",
        "nobuffer",
        "-flags",
        "low_delay",
        "-probesize",
        "32",
        "-analyzeduration",
        "0",
        "-y",
        "-f",
        "avfoundation",
        "-i",
        resolve_input_device(input_device),
    ]
    if duration_s is not None:
        base.extend(["-t", f"{duration_s:.3f}"])
    if enable_monitor:
        base.extend(
            [
                "-filter_complex",
                "[0:a]aformat=sample_fmts=flt:sample_rates=16000:channel_layouts=mono,asplit=2[record][monitor]",
                "-map",
                "[record]",
            ]
        )
    base.extend(["-ac", str(channels), "-ar", str(sample_rate)])
    if record_format == "ogg":
        base.extend(["-c:a", "libopus", "-b:a", "24k"])
    elif record_format == "wav":
        base.extend(["-c:a", "pcm_s16le"])
    else:
        raise ValueError(f"unsupported format: {record_format}")
    base.append(str(output_path))
    if enable_monitor:
        base.extend(["-map", "[monitor]", "-flush_packets", "1", "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1"])
    return base


def choose_record_backend(ffmpeg_bin: str | None) -> str:
    from .permissions import microphone_authorization_status

    if ffmpeg_bin is None:
        raise RuntimeError(_NO_FFMPEG)
    status = microphone_authorization_status()
    if status in {"denied", "restricted"}:
        raise RuntimeError(
            "麦克风权限未授予：请在「系统设置 → 隐私与安全性 → 麦克风」中允许运行 Recordian 的终端或应用，"
            "或运行 `recordian-macos check --open mic` 直接打开该设置页"
        )
    if not list_audio_devices(ffmpeg_bin):
        raise RuntimeError(_NO_MIC)
    return BACKEND
