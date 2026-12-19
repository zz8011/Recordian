from __future__ import annotations

import json
import math
import re
import struct
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DESKFLOW_ACTIVE_SCREEN_PATH = "~/.local/state/deskflow/active_screen.json"
DEFAULT_DESKFLOW_LOG_PATH = ""
_LOG_SWITCH_RE = re.compile(r'switch from "(?P<from>[^"]+)" to "(?P<to>[^"]+)"')
_LOG_READ_SIZE_BYTES = 512 * 1024


@dataclass(slots=True)
class DeskflowActiveScreenState:
    screen: str
    updated_at: str
    server_name: str
    path: str
    source: str = "state-file"


def load_deskflow_active_screen(path_value: str) -> DeskflowActiveScreenState:
    raw_path = str(path_value).strip() or DEFAULT_DESKFLOW_ACTIVE_SCREEN_PATH
    path = Path(raw_path).expanduser()
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("deskflow_active_screen_payload_not_object")

    screen = str(payload.get("screen", "")).strip()
    if not screen:
        raise ValueError("deskflow_active_screen_missing_screen")

    return DeskflowActiveScreenState(
        screen=screen,
        updated_at=str(payload.get("updated_at", "")).strip(),
        server_name=str(payload.get("server_name", "")).strip(),
        path=str(path),
        source="state-file",
    )


def resolve_deskflow_active_screen(
    *,
    state_path_value: str,
    log_path_value: str = "",
) -> DeskflowActiveScreenState:
    try:
        return load_deskflow_active_screen(state_path_value)
    except Exception as state_exc:  # noqa: BLE001
        try:
            return load_deskflow_active_screen_from_log(log_path_value)
        except Exception as log_exc:  # noqa: BLE001
            raise RuntimeError(f"state_unavailable:{state_exc};log_unavailable:{log_exc}") from log_exc


def load_deskflow_active_screen_from_log(path_value: str) -> DeskflowActiveScreenState:
    candidates = list(iter_deskflow_log_candidates(path_value))
    if not candidates:
        raise FileNotFoundError("deskflow_log_path_not_configured")

    for path in candidates:
        if not path.is_file():
            continue
        state = _parse_active_screen_from_log(path)
        if state is not None:
            return state
    raise FileNotFoundError("deskflow_log_switch_record_not_found")


def iter_deskflow_log_candidates(path_value: str) -> Iterable[Path]:
    raw_path = str(path_value).strip()
    seen: set[str] = set()

    def _yield(path: Path) -> Iterable[Path]:
        resolved = str(path.expanduser())
        if not resolved or resolved in seen:
            return []
        seen.add(resolved)
        return [Path(resolved)]

    if raw_path:
        yield from _yield(Path(raw_path))
        return

    home = Path.home()
    xdg_config_home = Path.home() / ".config"
    xdg_state_home = Path.home() / ".local" / "state"

    for candidate in (
        xdg_config_home / "Deskflow" / "deskflow-daemon.log",
        xdg_config_home / "deskflow" / "deskflow-daemon.log",
        xdg_config_home / "Deskflow" / "deskflow.log",
        xdg_config_home / "deskflow" / "deskflow.log",
        xdg_state_home / "Deskflow" / "deskflow-daemon.log",
        xdg_state_home / "deskflow" / "deskflow-daemon.log",
        home / "deskflow.log",
    ):
        yield from _yield(candidate)


def _parse_active_screen_from_log(path: Path) -> DeskflowActiveScreenState | None:
    text = _read_log_tail(path, max_bytes=_LOG_READ_SIZE_BYTES)
    latest_match = None
    for line in text.splitlines():
        match = _LOG_SWITCH_RE.search(line)
        if match is not None:
            latest_match = match
    if latest_match is None:
        return None

    timestamp = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(timespec="milliseconds")
    return DeskflowActiveScreenState(
        screen=latest_match.group("to").strip(),
        updated_at=timestamp.replace("+00:00", "Z"),
        server_name="",
        path=str(path),
        source="log-file",
    )


def _read_log_tail(path: Path, *, max_bytes: int) -> str:
    with path.open("rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        handle.seek(max(0, size - max(1, int(max_bytes))))
        data = handle.read()
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Hyprland multi-monitor active screen capture & coordinate normalization
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MonitorGeometry:
    """Hyprland monitor descriptor with physical and logical dimensions."""

    id: int
    name: str
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    focused: bool = False
    transform: int = 0

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("monitor name must not be empty")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("monitor dimensions must be positive")
        if self.scale <= 0 or not math.isfinite(self.scale):
            raise ValueError("monitor scale must be positive and finite")

    @property
    def _rotated(self) -> bool:
        return (self.transform % 2) == 1

    @property
    def physical_width(self) -> int:
        return self.height if self._rotated else self.width

    @property
    def physical_height(self) -> int:
        return self.width if self._rotated else self.height

    @property
    def logical_width(self) -> float:
        return self.physical_width / self.scale

    @property
    def logical_height(self) -> float:
        return self.physical_height / self.scale

    def contains_logical(self, gx: float, gy: float) -> bool:
        return self.x <= gx < self.x + self.logical_width and self.y <= gy < self.y + self.logical_height


@dataclass(frozen=True, slots=True)
class ScreenCapture:
    """Result of capturing a single Hyprland active monitor."""

    monitor: MonitorGeometry
    png_bytes: bytes
    capture_ms: float
    image_size: tuple[int, int] | None = None


def parse_monitors(raw: Any) -> list[MonitorGeometry]:
    """Parse ``hyprctl -j monitors`` JSON payload into ``MonitorGeometry`` list."""
    if isinstance(raw, (str, bytes)):
        raw = json.loads(raw)
    if not isinstance(raw, list):
        raise ValueError("hyprctl monitors payload must be a list")
    monitors: list[MonitorGeometry] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        monitors.append(
            MonitorGeometry(
                id=int(item.get("id", len(monitors))),
                name=name,
                x=int(item.get("x", 0)),
                y=int(item.get("y", 0)),
                width=int(item["width"]),
                height=int(item["height"]),
                scale=float(item.get("scale", 1.0) or 1.0),
                focused=bool(item.get("focused", False)),
                transform=int(item.get("transform", 0) or 0),
            )
        )
    return monitors


def parse_cursorpos(raw: Any) -> tuple[float, float]:
    """Parse ``hyprctl -j cursorpos`` JSON payload into global logical ``(x, y)``."""
    if isinstance(raw, (str, bytes)):
        raw = json.loads(raw)
    if not isinstance(raw, Mapping) or "x" not in raw or "y" not in raw:
        raise ValueError("hyprctl cursorpos payload must contain x and y")
    x, y = float(raw["x"]), float(raw["y"])
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError("hyprctl cursorpos coordinates must be finite")
    return x, y


def resolve_active_monitor(
    monitors: Iterable[MonitorGeometry],
    *,
    cursorpos: tuple[float, float] | None = None,
    locked_output: str | None = None,
) -> MonitorGeometry:
    """Pick the active monitor by lock override, cursor position, focus, or first."""
    items = list(monitors)
    if not items:
        raise ValueError("no monitors available")
    target = str(locked_output or "").strip()
    if target:
        for mon in items:
            if mon.name == target:
                return mon
        raise ValueError(f"locked monitor output not found: {target}")
    if cursorpos is not None:
        cx, cy = cursorpos
        for mon in items:
            if mon.contains_logical(cx, cy):
                return mon
    for mon in items:
        if mon.focused:
            return mon
    return items[0]


def _clamp01(value: float) -> float:
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"coordinate must be finite, got {value!r}")
    return max(0.0, min(1.0, fval))


def _clamp_in_dim(norm_val: float, dim: float) -> float:
    """Project clamped ``[0, 1]`` value strictly inside ``[0, dim)``."""
    n = _clamp01(norm_val)
    eps = max(1e-6, dim * 1e-7)
    upper = max(0.0, dim - eps)
    return min(n * dim, upper)


def parse_png_size(png_bytes: bytes) -> tuple[int, int] | None:
    """Extract ``(width, height)`` from a PNG IHDR chunk, or ``None`` if unavailable."""
    if len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n" or png_bytes[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", png_bytes[16:24])
    if width <= 0 or height <= 0:
        return None
    return width, height


class CoordinateMapper:
    """Bidirectional coordinate mapper for one monitor and optional resized image.

    Supports normalized ``[0, 1]`` coordinates, screenshot pixel coordinates,
    monitor-local logical coordinates, monitor-local physical pixels, and
    global Hyprland logical coordinates.
    """

    def __init__(self, monitor: MonitorGeometry, image_size: tuple[int, int] | None = None) -> None:
        self.monitor = monitor
        if image_size is not None:
            iw, ih = image_size
            if iw <= 0 or ih <= 0:
                raise ValueError("image_size dimensions must be positive")
            self.image_width = float(iw)
            self.image_height = float(ih)
        else:
            self.image_width = float(monitor.physical_width)
            self.image_height = float(monitor.physical_height)

    def norm_to_local_logical(self, nx: float, ny: float, *, clamp: bool = True) -> tuple[float, float]:
        if clamp:
            return (
                _clamp_in_dim(nx, self.monitor.logical_width),
                _clamp_in_dim(ny, self.monitor.logical_height),
            )
        fnx, fny = float(nx), float(ny)
        if not (math.isfinite(fnx) and math.isfinite(fny)):
            raise ValueError("coordinates must be finite")
        return fnx * self.monitor.logical_width, fny * self.monitor.logical_height

    def local_logical_to_norm(self, lx: float, ly: float, *, clamp: bool = False) -> tuple[float, float]:
        nx = lx / self.monitor.logical_width
        ny = ly / self.monitor.logical_height
        return (_clamp01(nx), _clamp01(ny)) if clamp else (nx, ny)

    def local_logical_to_global_logical(self, lx: float, ly: float) -> tuple[float, float]:
        return self.monitor.x + lx, self.monitor.y + ly

    def global_logical_to_local_logical(self, gx: float, gy: float) -> tuple[float, float]:
        return gx - self.monitor.x, gy - self.monitor.y

    def norm_to_global_logical(self, nx: float, ny: float, *, clamp: bool = True) -> tuple[float, float]:
        lx, ly = self.norm_to_local_logical(nx, ny, clamp=clamp)
        return self.local_logical_to_global_logical(lx, ly)

    def global_logical_to_norm(self, gx: float, gy: float, *, clamp: bool = False) -> tuple[float, float]:
        lx, ly = self.global_logical_to_local_logical(gx, gy)
        return self.local_logical_to_norm(lx, ly, clamp=clamp)

    def local_logical_to_physical(self, lx: float, ly: float) -> tuple[float, float]:
        return lx * self.monitor.scale, ly * self.monitor.scale

    def physical_to_local_logical(self, px: float, py: float) -> tuple[float, float]:
        return px / self.monitor.scale, py / self.monitor.scale

    def norm_to_physical(self, nx: float, ny: float, *, clamp: bool = True) -> tuple[float, float]:
        if clamp:
            return (
                _clamp_in_dim(nx, float(self.monitor.physical_width)),
                _clamp_in_dim(ny, float(self.monitor.physical_height)),
            )
        fnx, fny = float(nx), float(ny)
        if not (math.isfinite(fnx) and math.isfinite(fny)):
            raise ValueError("coordinates must be finite")
        return fnx * self.monitor.physical_width, fny * self.monitor.physical_height

    def physical_to_norm(self, px: float, py: float, *, clamp: bool = False) -> tuple[float, float]:
        nx = px / self.monitor.physical_width
        ny = py / self.monitor.physical_height
        return (_clamp01(nx), _clamp01(ny)) if clamp else (nx, ny)

    def image_px_to_norm(self, ix: float, iy: float, *, clamp: bool = True) -> tuple[float, float]:
        nx = ix / self.image_width
        ny = iy / self.image_height
        return (_clamp01(nx), _clamp01(ny)) if clamp else (nx, ny)

    def norm_to_image_px(self, nx: float, ny: float, *, clamp: bool = True) -> tuple[float, float]:
        if clamp:
            return (
                _clamp_in_dim(nx, self.image_width),
                _clamp_in_dim(ny, self.image_height),
            )
        fnx, fny = float(nx), float(ny)
        if not (math.isfinite(fnx) and math.isfinite(fny)):
            raise ValueError("coordinates must be finite")
        return fnx * self.image_width, fny * self.image_height

    def image_px_to_local_logical(self, ix: float, iy: float, *, clamp: bool = True) -> tuple[float, float]:
        nx, ny = self.image_px_to_norm(ix, iy, clamp=clamp)
        return self.norm_to_local_logical(nx, ny, clamp=False)

    def local_logical_to_image_px(self, lx: float, ly: float, *, clamp: bool = False) -> tuple[float, float]:
        nx, ny = self.local_logical_to_norm(lx, ly, clamp=clamp)
        return self.norm_to_image_px(nx, ny, clamp=False)

    def image_px_to_global_logical(self, ix: float, iy: float, *, clamp: bool = True) -> tuple[float, float]:
        lx, ly = self.image_px_to_local_logical(ix, iy, clamp=clamp)
        return self.local_logical_to_global_logical(lx, ly)

    def global_logical_to_physical_on_monitor(self, gx: float, gy: float) -> tuple[float, float]:
        lx, ly = self.global_logical_to_local_logical(gx, gy)
        return self.local_logical_to_physical(lx, ly)


def _default_hyprctl_query(subject: str) -> Any:
    proc = subprocess.run(
        ["hyprctl", "-j", subject],
        capture_output=True,
        text=True,
        timeout=1.5,
        check=True,
    )
    return json.loads(proc.stdout)


def _default_run_grim(cmd: list[str]) -> bytes:
    proc = subprocess.run(cmd, capture_output=True, timeout=5.0, check=True)
    return proc.stdout


def capture_active_screen(
    *,
    locked_output: str | None = None,
    hide_overlay: Callable[[], Any] | None = None,
    restore_overlay: Callable[[], Any] | None = None,
    overlay_guard: Any | None = None,
    query_fn: Callable[[str], Any] | None = None,
    run_fn: Callable[[list[str]], bytes] | None = None,
) -> ScreenCapture:
    """Capture the active Hyprland monitor as PNG while suppressing self-overlay.

    Uses ``grim -o <output> -t png -l 1 -``. If ``overlay_guard`` (a context
    manager) is provided it wraps the capture; otherwise ``hide_overlay`` /
    ``restore_overlay`` run in a ``try ... finally`` block so the overlay is
    always restored even on capture failure.
    """
    query = query_fn or _default_hyprctl_query
    runner = run_fn or _default_run_grim
    monitors = parse_monitors(query("monitors"))
    cursorpos: tuple[float, float] | None = None
    if not str(locked_output or "").strip():
        try:
            cursorpos = parse_cursorpos(query("cursorpos"))
        except (OSError, ValueError, subprocess.SubprocessError):
            cursorpos = None
    monitor = resolve_active_monitor(monitors, cursorpos=cursorpos, locked_output=locked_output)
    cmd = ["grim", "-o", monitor.name, "-t", "png", "-l", "1", "-"]

    started = time.perf_counter()
    cm = overlay_guard if overlay_guard is not None else nullcontext()
    with cm:
        if hide_overlay is not None:
            hide_overlay()
        try:
            png_bytes = runner(cmd)
        finally:
            if restore_overlay is not None:
                restore_overlay()
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if not png_bytes:
        raise RuntimeError(f"grim returned empty image for monitor {monitor.name}")
    return ScreenCapture(
        monitor=monitor,
        png_bytes=png_bytes,
        capture_ms=elapsed_ms,
        image_size=parse_png_size(png_bytes),
    )
