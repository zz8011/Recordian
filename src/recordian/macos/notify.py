"""Notifications through ``osascript`` with argv-passed title/body (no AppleScript string interpolation)."""

from __future__ import annotations

import subprocess
from itertools import chain

from ..linux_notify import Notification, Notifier, NotifyError

# Title/body travel as argv items, never inside the script text: a body containing
# `"` or `"` & (do shell script …) & "` stays inert data.
_SCRIPT_LINES = (
    "on run argv",
    'display notification (item 2 of argv) with title (item 1 of argv)',
    "return",
    "end run",
)


def build_osascript_cmd(title: str, body: str) -> list[str]:
    return ["osascript", *chain.from_iterable(("-e", line) for line in _SCRIPT_LINES), "--", title, body]


class OSAScriptNotifier(Notifier):
    backend_name = "osascript"

    def notify(self, notification: Notification) -> None:
        cmd = build_osascript_cmd(notification.title, notification.body)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NotifyError(f"osascript notification failed: {exc}") from exc
        if proc.returncode != 0:
            raise NotifyError(f"osascript notification failed: {proc.stderr.strip()}")
