"""Generate / install / remove a per-user LaunchAgent so dictation starts at login."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.recordian.macos"


def launchagent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def build_launchagent_plist(argv: list[str] | None = None) -> dict[str, object]:
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "recordian.macos.cli", *(argv or ["run"])],
        "RunAtLoad": True,
        "KeepAlive": True,
        "EnvironmentVariables": {"PATH": f"{Path(sys.executable).parent}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
        "StandardErrorPath": str(Path.home() / "Library" / "Logs" / "recordian-macos.log"),
    }


def install(argv: list[str] | None = None) -> Path:
    path = launchagent_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        plistlib.dump(build_launchagent_plist(argv), handle)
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
