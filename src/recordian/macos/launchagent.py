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


def status() -> str:
    path = launchagent_path()
    if not path.exists():
        return "not installed"
    proc = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return "installed, not loaded"
    state = next((line.split("=", 1)[1].strip() for line in proc.stdout.splitlines() if "state =" in line), "?")
    return f"installed, loaded, state={state}"
