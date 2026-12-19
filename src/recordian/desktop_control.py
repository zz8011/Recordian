"""User-local control socket for compositor-owned Wayland hotkeys.

The existing hotkey state machine receives the same press/release edges as
pynput. The compositor owns the actual bindings; no global key snooping is
needed. Requests are acknowledged once and never retried automatically.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def socket_path() -> Path:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    return runtime / "recordian" / "control.sock"


class ControlServer:
    def __init__(
        self,
        on_press,
        on_release,
        trigger_keys,
        toggle_keys,
        on_exit,
        *,
        path=None,
        get_status=None,
        on_agent_press=None,
        on_agent_release=None,
        on_emergency_stop=None,
        on_vision_mentor=None,
        on_vision_act=None,
    ):
        self.path = Path(path) if path else socket_path()
        self.on_press, self.on_release = on_press, on_release
        self.trigger_keys, self.toggle_keys = sorted(trigger_keys), sorted(toggle_keys)
        self.on_exit = on_exit
        self.get_status: Callable[[], str] = get_status or (lambda: "idle")
        self.on_agent_press = on_agent_press
        self.on_agent_release = on_agent_release
        self.on_emergency_stop = on_emergency_stop
        self.on_vision_mentor = on_vision_mentor
        self.on_vision_act = on_vision_act
        self.server = None

    def __enter__(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Recordian control directory must be owned by this user with mode 0700")
        # The daemon's existing flock guarantees a single owner. A socket left
        # by a previous crash may be removed; never replace a regular file.
        if self.path.exists() or self.path.is_symlink():
            info = self.path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError("Unexpected file at Recordian control socket path")
            self.path.unlink()
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(self.path))
        self.path.chmod(0o600)
        self.server.listen(8)
        self.server.settimeout(0.1)
        return self

    def dispatch(self, action: str) -> str:
        if action == "ping":
            return "ready"
        if action == "status":
            return self.get_status()
        if action == "toggle":
            if not self.toggle_keys:
                return "error: hotkey not configured"
            try:
                for key in self.toggle_keys:
                    self.on_press(key)
            finally:
                for key in self.toggle_keys:
                    self.on_release(key)
            return "ok"
        if action == "exit":
            self.on_exit()
            return "ok"
        if action == "emergency-stop":
            if self.on_emergency_stop is None:
                return "error: emergency stop not configured"
            self.on_emergency_stop()
            return "ok"
        if action == "vision-mentor" or action.startswith("vision-mentor "):
            if self.on_vision_mentor is None:
                return "error: vision mentor not configured"
            prompt = action[len("vision-mentor") :].strip()
            result = self.on_vision_mentor(prompt)
            return "ok" if result is not False else "error: vision mentor not started"
        if action == "vision-act" or action.startswith("vision-act "):
            if self.on_vision_act is None:
                return "error: vision act not configured"
            prompt = action[len("vision-act") :].strip()
            result = self.on_vision_act(prompt)
            return "ok" if result is not False else "error: vision act not started"
        if action == "agent-press":
            if self.on_agent_press is None:
                return "error: agent hotkey not configured"
            return "ok" if self.on_agent_press() else "error: agent capture not started"
        if action == "agent-release":
            if self.on_agent_release is None:
                return "error: agent hotkey not configured"
            self.on_agent_release()
            return "ok"
        if action not in {"ptt-press", "ptt-release", "toggle-press", "toggle-release"}:
            return "error: unknown action"
        keys = self.trigger_keys if action.startswith("ptt-") else self.toggle_keys
        if not keys:
            return "error: hotkey not configured"
        callback = self.on_press if action.endswith("-press") else self.on_release
        for key in keys:
            callback(key)
        return "ok"

    def poll(self):
        try:
            conn, _ = self.server.accept()
        except TimeoutError:
            return
        with conn:
            conn.settimeout(0.5)
            try:
                data = b""
                while b"\n" not in data and len(data) <= 2048:
                    part = conn.recv(2049 - len(data))
                    if not part:
                        break
                    data += part
                if not data.endswith(b"\n") or len(data) > 2048:
                    reply = "error: invalid request"
                else:
                    reply = self.dispatch(data[:-1].decode("utf-8"))
                conn.sendall((reply + "\n").encode())
            except (OSError, UnicodeError):
                return

    def __exit__(self, *exc):
        if self.server:
            self.server.close()
        self.path.unlink(missing_ok=True)


def send_action(action: str, *, path=None) -> str:
    from recordian.protocol_constants import DAEMON_STATUSES

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path or socket_path()))
        client.sendall((action + "\n").encode("utf-8"))
        reply = client.recv(256).decode().strip()
        allowed = DAEMON_STATUSES if action == "status" else {"ok", "ready"}
        if reply not in allowed:
            raise RuntimeError(reply or "No acknowledgement; action outcome unknown")
        return reply


def main():
    parser = argparse.ArgumentParser(description="Control the running Recordian desktop daemon")
    parser.add_argument(
        "action",
        choices=[
            "ping",
            "status",
            "watch-status",
            "toggle",
            "ptt-press",
            "ptt-release",
            "agent-press",
            "agent-release",
            "toggle-press",
            "toggle-release",
            "emergency-stop",
            "vision-mentor",
            "vision-act",
            "exit",
        ],
    )
    args = parser.parse_args()
    if args.action == "watch-status":
        previous = None
        try:
            while True:
                try:
                    status = send_action("status")
                except (OSError, RuntimeError):
                    status = "stopped"
                if status != previous:
                    print(json.dumps({"alt": status, "class": status}), flush=True)
                    previous = status
                time.sleep(0.5)
        except (KeyboardInterrupt, BrokenPipeError):
            return
    try:
        print(send_action(args.action))
    except (OSError, RuntimeError) as exc:
        parser.exit(1, f"Recordian is unavailable or did not acknowledge the action: {exc}\n")


if __name__ == "__main__":
    main()


# ---------------------------------------------------------------------------
# Hyprland v0.57.2 Lua deterministic control backend & physical kill-switch
# ---------------------------------------------------------------------------

WLRCTL_INSTALL_HINT = "omarchy pkg aur add wlrctl"
_VALID_POINTER_BUTTONS = frozenset({"left", "right", "middle"})
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9@._:/#=][A-Za-z0-9@._:/#=-]{0,127}$")


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def default_cursorpos_fn() -> tuple[float, float]:
    """Query current global logical cursor coordinates via ``hyprctl -j cursorpos``."""
    from .deskflow_active_screen import parse_cursorpos

    proc = subprocess.run(
        ["hyprctl", "-j", "cursorpos"],
        capture_output=True,
        text=True,
        timeout=1.0,
        check=True,
    )
    return parse_cursorpos(proc.stdout)


@dataclass(frozen=True, slots=True)
class DesktopActionResult:
    """Structured result for pointer, focus, or text control operations."""

    ok: bool
    backend: str
    action: str
    detail: str = ""
    error: str = ""
    install_hint: str = ""


class EmergencyStopGuard:
    """Safety kill-switch triggered by hotkey signal or physical cursor takeover."""

    def __init__(
        self,
        *,
        displacement_threshold_px: float = 45.0,
        on_abort: Callable[[str], Any] | None = None,
    ) -> None:
        self.displacement_threshold_px = max(1.0, float(displacement_threshold_px))
        self._abort_callbacks: list[Callable[[str], Any]] = []
        if on_abort is not None:
            self._abort_callbacks.append(on_abort)
        self._lock = threading.Lock()
        self._triggered = False
        self._reason = ""
        self._intended_cursor: tuple[float, float] | None = None

    def add_abort_callback(self, callback: Callable[[str], Any]) -> None:
        """Register an abort listener (idempotent), even on externally supplied guards."""
        with self._lock:
            if callback not in self._abort_callbacks:
                self._abort_callbacks.append(callback)

    @property
    def is_triggered(self) -> bool:
        with self._lock:
            return self._triggered

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    def trigger(self, reason: str = "hotkey") -> bool:
        """Trip kill-switch; runs registered abort callbacks once per trip transition."""
        fire = False
        callbacks: list[Callable[[str], Any]] = []
        with self._lock:
            if not self._triggered:
                self._triggered = True
                self._reason = reason
                callbacks = list(self._abort_callbacks)
                fire = True
        for callback in callbacks:
            try:
                callback(reason)
            except Exception:  # noqa: BLE001
                pass
        return fire

    def reset(self) -> None:
        with self._lock:
            self._triggered = False
            self._reason = ""
            self._intended_cursor = None

    def record_intended_cursor(self, x: float, y: float) -> None:
        with self._lock:
            self._intended_cursor = (float(x), float(y))

    def check_cursor_takeover(self, current_x: float, current_y: float) -> bool:
        """Return True and trip kill-switch if user moved cursor past threshold."""
        with self._lock:
            if self._triggered:
                return True
            baseline = self._intended_cursor
        if baseline is None:
            self.record_intended_cursor(current_x, current_y)
            return False
        distance = math.hypot(float(current_x) - baseline[0], float(current_y) - baseline[1])
        if distance > self.displacement_threshold_px:
            self.trigger(f"cursor_takeover:{distance:.1f}px")
            return True
        return False


def build_hyprland_cursor_move_cmd(x: float, y: float) -> list[str]:
    """Hyprland v0.57.2+ Lua syntax (legacy ``movecursor X Y`` fails with syntax error 3)."""
    if not (_is_finite_number(x) and _is_finite_number(y)):
        raise ValueError(f"cursor coordinates must be finite numbers, got ({x!r}, {y!r})")
    xi = int(round(x))
    yi = int(round(y))
    return ["hyprctl", "dispatch", f"hl.dsp.cursor.move({{ x = {xi}, y = {yi} }})"]


def build_hyprland_focus_last_cmd() -> list[str]:
    """Hyprland v0.57.2+ Lua focus-last dispatch command."""
    return ["hyprctl", "dispatch", "hl.dsp.focus({ last = true })"]


class HyprlandDesktopController:
    """Deterministic desktop action backend with emergency-stop gating.

    Priority order:
    - Text commit: delegates strictly to Recordian's ``TextCommitter``
      (``fcitx/recordian-commit`` or focus-checked ``WaylandClipboardCommitter``),
      never bare ``wtype`` typing.
    - Pointer/AT-SPI actions: prefers ``cua-driver`` / ``agent-desktop`` when
      available; falls back to Hyprland Lua ``hl.dsp.cursor.move`` for moves
      and ``wlrctl`` for click/scroll (emitting an explicit install hint when
      ``wlrctl`` is absent, without installing packages automatically).
    """

    def __init__(
        self,
        *,
        kill_switch: EmergencyStopGuard | None = None,
        text_committer: Any | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        run_fn: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
        cursorpos_fn: Callable[[], tuple[float, float]] | None = None,
    ) -> None:
        self.kill_switch = kill_switch or EmergencyStopGuard()
        self.text_committer = text_committer
        self._which = which_fn or shutil.which
        self._run = run_fn or (
            lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        )
        self._cursorpos_fn = cursorpos_fn

    def check_cursor_takeover(self) -> DesktopActionResult | None:
        """Poll ``cursorpos_fn`` and trip ``kill_switch`` if user moved the cursor."""
        return self._guard_active("cursor_check")

    def _safe_run(
        self,
        cmd: list[str],
        *,
        backend: str,
        action: str,
    ) -> subprocess.CompletedProcess[str] | DesktopActionResult:
        try:
            return self._run(cmd)
        except (OSError, subprocess.SubprocessError) as exc:
            return DesktopActionResult(
                ok=False,
                backend=backend,
                action=action,
                error=f"subprocess_error:{type(exc).__name__}:{exc}",
            )

    def _guard_active(self, action: str) -> DesktopActionResult | None:
        if self.kill_switch.is_triggered:
            return DesktopActionResult(
                ok=False,
                backend="kill_switch",
                action=action,
                error=f"aborted:{self.kill_switch.reason}",
            )
        if self._cursorpos_fn is not None:
            try:
                cx, cy = self._cursorpos_fn()
            except Exception:
                return None
            if not (_is_finite_number(cx) and _is_finite_number(cy)):
                return None
            if self.kill_switch.check_cursor_takeover(cx, cy):
                return DesktopActionResult(
                    ok=False,
                    backend="kill_switch",
                    action=action,
                    error=f"aborted:{self.kill_switch.reason}",
                )
        return None

    def _preferred_driver(self) -> tuple[str, str] | None:
        for name in ("cua-driver", "agent-desktop"):
            resolved = self._which(name)
            if resolved:
                return name, resolved
        return None

    def move_cursor(self, x: float, y: float) -> DesktopActionResult:
        blocked = self._guard_active("move_cursor")
        if blocked is not None:
            return blocked
        if not (_is_finite_number(x) and _is_finite_number(y)):
            return DesktopActionResult(
                ok=False, backend="validation", action="move_cursor", error="invalid_coordinates"
            )
        driver = self._preferred_driver()
        if driver is not None:
            name, exe = driver
            cmd = [exe, "move", "--", str(int(round(x))), str(int(round(y)))]
            proc = self._safe_run(cmd, backend=name, action="move_cursor")
            if isinstance(proc, subprocess.CompletedProcess) and proc.returncode == 0:
                self.kill_switch.record_intended_cursor(x, y)
                return DesktopActionResult(ok=True, backend=name, action="move_cursor", detail=(proc.stdout or "").strip())
        # Fallback: Hyprland v0.57.2 Lua cursor move (preflight hyprctl + strict "ok" check)
        hyprctl = self._which("hyprctl")
        if not hyprctl:
            return DesktopActionResult(
                ok=False,
                backend="hyprctl-lua",
                action="move_cursor",
                error="missing_hyprctl",
            )
        cmd = build_hyprland_cursor_move_cmd(x, y)
        cmd[0] = hyprctl
        proc = self._safe_run(cmd, backend="hyprctl-lua", action="move_cursor")
        if isinstance(proc, DesktopActionResult):
            return proc
        out = (proc.stdout or "").strip()
        ok = proc.returncode == 0 and out.lower() == "ok"
        if ok:
            self.kill_switch.record_intended_cursor(x, y)
            return DesktopActionResult(ok=True, backend="hyprctl-lua", action="move_cursor", detail=out)
        return DesktopActionResult(
            ok=False,
            backend="hyprctl-lua",
            action="move_cursor",
            error=out or (proc.stderr or "").strip() or f"rc={proc.returncode}",
        )

    def focus_last(self) -> DesktopActionResult:
        blocked = self._guard_active("focus_last")
        if blocked is not None:
            return blocked
        hyprctl = self._which("hyprctl")
        if not hyprctl:
            return DesktopActionResult(
                ok=False,
                backend="hyprctl-lua",
                action="focus_last",
                error="missing_hyprctl",
            )
        cmd = build_hyprland_focus_last_cmd()
        cmd[0] = hyprctl
        proc = self._safe_run(cmd, backend="hyprctl-lua", action="focus_last")
        if isinstance(proc, DesktopActionResult):
            return proc
        out = (proc.stdout or "").strip()
        ok = proc.returncode == 0 and out.lower() == "ok"
        return DesktopActionResult(
            ok=ok,
            backend="hyprctl-lua",
            action="focus_last",
            detail=out if ok else "",
            error="" if ok else (out or (proc.stderr or "").strip() or f"rc={proc.returncode}"),
        )

    def _refresh_intended_cursor_after_ref(self, fallback_x: float | None, fallback_y: float | None) -> None:
        if self._cursorpos_fn is not None:
            try:
                cx, cy = self._cursorpos_fn()
            except Exception:  # noqa: BLE001
                cx = cy = float("nan")
            if _is_finite_number(cx) and _is_finite_number(cy):
                self.kill_switch.record_intended_cursor(cx, cy)
                return
        if fallback_x is not None and fallback_y is not None:
            self.kill_switch.record_intended_cursor(fallback_x, fallback_y)

    def click(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        button: str = "left",
        ref: str = "",
    ) -> DesktopActionResult:
        blocked = self._guard_active("click")
        if blocked is not None:
            return blocked
        clean_button = str(button or "").strip().lower()
        if clean_button not in _VALID_POINTER_BUTTONS:
            return DesktopActionResult(
                ok=False, backend="validation", action="click", error=f"invalid_button:{clean_button!r}"
            )
        clean_ref = str(ref or "").strip()
        if clean_ref and (clean_ref.startswith("-") or not _SAFE_REF_RE.fullmatch(clean_ref)):
            return DesktopActionResult(
                ok=False, backend="validation", action="click", error=f"invalid_ref:{clean_ref!r}"
            )
        has_x = x is not None
        has_y = y is not None
        if has_x != has_y:
            return DesktopActionResult(
                ok=False, backend="validation", action="click", error="incomplete_coordinates"
            )
        if has_x and has_y and not (_is_finite_number(x) and _is_finite_number(y)):
            return DesktopActionResult(
                ok=False, backend="validation", action="click", error="invalid_coordinates"
            )
        driver = self._preferred_driver()
        if driver is not None:
            name, exe = driver
            if clean_ref:
                cmd = [exe, "click", "--", clean_ref]
            elif x is not None and y is not None:
                cmd = [exe, "click", "--button", clean_button, "--", str(int(round(x))), str(int(round(y)))]
            else:
                cmd = [exe, "click", "--button", clean_button]
            proc = self._safe_run(cmd, backend=name, action="click")
            if isinstance(proc, subprocess.CompletedProcess) and proc.returncode == 0:
                if clean_ref:
                    self._refresh_intended_cursor_after_ref(x, y)
                elif x is not None and y is not None:
                    self.kill_switch.record_intended_cursor(x, y)
                return DesktopActionResult(ok=True, backend=name, action="click", detail=(proc.stdout or "").strip())
            if clean_ref:
                # Never fall back to blind coordinate clicking when an explicit ref failed.
                err = (
                    proc.error
                    if isinstance(proc, DesktopActionResult)
                    else ((proc.stderr or "").strip() or (proc.stdout or "").strip() or f"rc={proc.returncode}")
                )
                return DesktopActionResult(
                    ok=False,
                    backend=name,
                    action="click",
                    error=f"ref_click_failed:{clean_ref}:{err}",
                )
        elif clean_ref:
            # Explicit ref requested without a semantic driver: fail closed instead of blind-clicking.
            return DesktopActionResult(
                ok=False,
                backend="cua-driver",
                action="click",
                error=f"ref_driver_unavailable:{clean_ref}",
            )
        if x is not None and y is not None:
            moved = self.move_cursor(x, y)
            if not moved.ok:
                return DesktopActionResult(
                    ok=False, backend=moved.backend, action="click", error=moved.error, install_hint=moved.install_hint
                )
        elif not clean_ref:
            return DesktopActionResult(
                ok=False, backend="validation", action="click", error="missing_click_target"
            )
        wlrctl = self._which("wlrctl")
        if not wlrctl:
            return DesktopActionResult(
                ok=False,
                backend="wlrctl",
                action="click",
                error="missing_wlrctl",
                install_hint=WLRCTL_INSTALL_HINT,
            )
        # wlrctl pointer click expects positional button name without "--"; button is allowlisted above.
        proc = self._safe_run([wlrctl, "pointer", "click", clean_button], backend="wlrctl", action="click")
        if isinstance(proc, DesktopActionResult):
            return proc
        ok = proc.returncode == 0
        return DesktopActionResult(
            ok=ok,
            backend="wlrctl",
            action="click",
            detail=(proc.stdout or "").strip() if ok else "",
            error="" if ok else ((proc.stderr or "").strip() or f"rc={proc.returncode}"),
        )

    def scroll(self, dy: float, dx: float = 0.0) -> DesktopActionResult:
        blocked = self._guard_active("scroll")
        if blocked is not None:
            return blocked
        if not (_is_finite_number(dy) and _is_finite_number(dx)):
            return DesktopActionResult(
                ok=False, backend="validation", action="scroll", error="invalid_scroll_delta"
            )
        dy_i = int(round(dy))
        dx_i = int(round(dx))
        driver = self._preferred_driver()
        if driver is not None:
            name, exe = driver
            cmd = [exe, "scroll", "--", str(dy_i), str(dx_i)]
            proc = self._safe_run(cmd, backend=name, action="scroll")
            if isinstance(proc, subprocess.CompletedProcess) and proc.returncode == 0:
                return DesktopActionResult(ok=True, backend=name, action="scroll", detail=(proc.stdout or "").strip())
        wlrctl = self._which("wlrctl")
        if not wlrctl:
            return DesktopActionResult(
                ok=False,
                backend="wlrctl",
                action="scroll",
                error="missing_wlrctl",
                install_hint=WLRCTL_INSTALL_HINT,
            )
        # wlrctl pointer scroll expects positional integer deltas without "--".
        proc = self._safe_run(
            [wlrctl, "pointer", "scroll", str(dy_i), str(dx_i)],
            backend="wlrctl",
            action="scroll",
        )
        if isinstance(proc, DesktopActionResult):
            return proc
        ok = proc.returncode == 0
        return DesktopActionResult(
            ok=ok,
            backend="wlrctl",
            action="scroll",
            detail=(proc.stdout or "").strip() if ok else "",
            error="" if ok else ((proc.stderr or "").strip() or f"rc={proc.returncode}"),
        )

    def type_text(self, text: str) -> DesktopActionResult:
        """Commit text exclusively via Recordian's ``TextCommitter`` (no bare ``wtype``)."""
        blocked = self._guard_active("type_text")
        if blocked is not None:
            return blocked
        if self.text_committer is None:
            return DesktopActionResult(
                ok=False,
                backend="linux_commit",
                action="type_text",
                error="text_committer_not_configured",
            )
        result = self.text_committer.commit(text)
        return DesktopActionResult(
            ok=bool(getattr(result, "committed", False)),
            backend=str(getattr(result, "backend", "linux_commit")),
            action="type_text",
            detail=str(getattr(result, "detail", "")),
            error="" if getattr(result, "committed", False) else str(getattr(result, "outcome", "failed")),
        )
