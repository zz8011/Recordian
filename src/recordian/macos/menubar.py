"""Optional menu-bar status item. Degrades to ``None`` when ``rumps`` is absent.

The item only starts/stops the dictation daemon as a child process, so the menu bar never
becomes part of the dictation path: losing it costs nothing but the icon.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

MISSING_DEPS_MESSAGE = "菜单栏状态不可用：未安装 rumps（可选依赖，uv pip install rumps），听写功能不受影响"
DAEMON_ARGV = [sys.executable, "-m", "recordian.macos.cli", "run"]


def build_app(*, spawn_argv: list[str] = DAEMON_ARGV) -> Any | None:
    try:
        import rumps
    except ImportError:
        return None

    class RecordianApp(rumps.App):
        def __init__(self) -> None:
            super().__init__("Recordian", "●", quit_button=None)
            self._daemon: subprocess.Popen[bytes] | None = None

        @rumps.clicked("开始/停止听写")
        def _toggle(self, _sender: object) -> None:
            daemon = self._daemon
            if daemon is not None and daemon.poll() is None:
                daemon.terminate()
                self._daemon = None
                self.title = "●"
                return
            self._daemon = subprocess.Popen(spawn_argv)
            self.title = "■"

        @rumps.clicked("权限与连通性自检")
        def _check(self, _sender: object) -> None:
            report = subprocess.run(
                spawn_argv[:-1] + ["check"], capture_output=True, text=True, check=False
            ).stdout
            rumps.Window(report or "自检无输出", "Recordian 自检").run()

        @rumps.clicked("退出")
        def _quit(self, _sender: object) -> None:
            if self._daemon is not None and self._daemon.poll() is None:
                self._daemon.terminate()
            rumps.quit_application()

    return RecordianApp()
