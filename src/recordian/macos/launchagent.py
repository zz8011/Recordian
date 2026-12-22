"""Generate / install / remove a per-user LaunchAgent so dictation starts at login."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.recordian.macos"
DEFAULT_APP_EXECUTABLE = Path("/Applications/Recordian.app/Contents/MacOS/Recordian")


def launchagent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def build_launchagent_plist(
    argv: list[str] | None = None,
    *,
    app_executable: Path | str | None = None,
    venv_bin: Path | str | None = None,
) -> dict[str, object]:
    """Build LaunchAgent plist dictionary.

    When ``app_executable`` is provided, points directly at the signed Mach-O binary
    (e.g. ``/Applications/Recordian.app/Contents/MacOS/Recordian``) so launchd attributes
    TCC permissions to ``com.zz8011.recordian`` rather than bare ``python3.12``.
    ``KeepAlive.SuccessfulExit = False`` auto-restarts on crashes while respecting clean quit.
    """
    log_path = str(Path.home() / "Library" / "Logs" / "recordian-macos.log")
    if app_executable is not None:
        program_args = [str(app_executable), *(argv or ["app"])]
        path_prefix = str(venv_bin) if venv_bin is not None else str(Path(sys.executable).parent)
    else:
        program_args = [sys.executable, "-m", "recordian.macos.cli", *(argv or ["run"])]
        path_prefix = str(Path(sys.executable).parent)
    return {
        "Label": LABEL,
        "ProgramArguments": program_args,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "EnvironmentVariables": {"PATH": f"{path_prefix}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }


def install(
    argv: list[str] | None = None,
    *,
    app_executable: Path | str | None = None,
    venv_bin: Path | str | None = None,
) -> Path:
    path = launchagent_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        plistlib.dump(
            build_launchagent_plist(argv, app_executable=app_executable, venv_bin=venv_bin),
            handle,
        )
    subprocess.run(
        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], capture_output=True, text=True, check=False
    )
    return path


def uninstall() -> list[str]:
    messages = []
    proc = subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True, check=False)
    messages.append(f"bootout: {'ok' if proc.returncode == 0 else proc.stderr.strip() or 'not loaded'}")
    path = launchagent_path()
    if path.exists():
        path.unlink()
        messages.append(f"removed {path.name}")
    else:
        messages.append("plist not installed")
    return messages


def find_matching_recordian_pids(
    ps_output: str,
    *,
    app_executable: str,
    lock_pid: int | None = None,
    self_pid: int | None = None,
    parent_pid: int | None = None,
) -> list[int]:
    """Return PIDs matching the installed Recordian app or legacy bare-Python daemon.

    Uses strict literal comparisons (never regex ``pkill -f``/``pgrep -f``) so paths containing
    regex metacharacters like ``.app`` cannot match unrelated commands such as ``RecordianXapp``.
    """
    app_exec = app_executable.strip()
    skip = {p for p in (self_pid, parent_pid) if p is not None}
    matched: list[int] = []
    seen: set[int] = set()

    for line in ps_output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid <= 1 or pid in skip or pid in seen:
            continue
        comm = parts[1]
        args = parts[2] if len(parts) >= 3 else comm
        tokens = args.split()
        comm_base = os.path.basename(comm).lower()

        exact_app = bool(
            app_exec
            and (comm == app_exec or args == app_exec or args.startswith(app_exec + " "))
        )
        legacy_cli = False
        if comm_base.startswith("python"):
            for idx in range(len(tokens) - 1):
                if tokens[idx] == "-m" and tokens[idx + 1] in ("recordian.macos.cli", "recordian.hotkey_dictate"):
                    if tokens[idx + 1] == "recordian.hotkey_dictate":
                        legacy_cli = True
                    else:
                        next_tok = tokens[idx + 2] if idx + 2 < len(tokens) else "run"
                        legacy_cli = next_tok in ("run", "app") or next_tok.startswith("-")
                    break
        elif comm_base in ("recordian-macos", "recordian-hotkey-dictate"):
            legacy_cli = True

        lock_match = lock_pid is not None and pid == lock_pid and "recordian" in args.lower()

        if exact_app or legacy_cli or lock_match:
            seen.add(pid)
            matched.append(pid)

    return matched


def status() -> str:
    path = launchagent_path()
    if not path.exists():
        return "not installed"
    proc = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return "installed, not loaded"
    state = next((line.split("=", 1)[1].strip() for line in proc.stdout.splitlines() if "state =" in line), "?")
    return f"installed, loaded, state={state}"
