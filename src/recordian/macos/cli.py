"""``recordian-macos`` entry point: dictation daemon plus permission/connectivity self-check."""

from __future__ import annotations

import argparse
import platform
import shutil
import sys
from pathlib import Path

from . import launchagent, menubar, status_app
from .audio import BACKEND as RECORD_BACKEND
from .audio import choose_record_backend, list_audio_devices, resolve_ffmpeg_binary
from .commit import BACKEND as COMMIT_BACKEND
from .notify import OSAScriptNotifier
from .permissions import (
    PRIVACY_SETTINGS_URLS,
    accessibility_trusted,
    input_monitoring_trusted,
    microphone_authorization_status,
    open_privacy_settings,
    probe_endpoint,
)

LABEL_MIC = "麦克风 (Microphone)"
LABEL_ACCESSIBILITY = "辅助功能 (Accessibility)"
LABEL_INPUT = "输入监控 (Input Monitoring)"


def _add_shared_options(parser: argparse.ArgumentParser, *, default: object) -> None:
    parser.add_argument("--asr-endpoint", default=default, help="ASR endpoint to probe during check")
    parser.add_argument(
        "--open",
        choices=sorted(PRIVACY_SETTINGS_URLS),
        default=default,
        help="open a System Settings privacy pane: mic / accessibility / input / automation",
    )


def build_parser() -> argparse.ArgumentParser:
    """``--asr-endpoint`` and ``--open`` belong to the self-check and its settings shortcut.

    They are accepted before or after ``check`` (``--check --asr-endpoint …``). ``run`` owns none of
    them: it forwards everything to the dictation daemon, including its own ``--asr-endpoint``.
    """
    parser = argparse.ArgumentParser(prog="recordian-macos", description="Recordian macOS 原生听写入口")
    parser.add_argument("--check", action="store_true", help="run the self-check and exit (same as `check`)")
    parser.add_argument(
        "--menubar",
        action="store_true",
        help="start the native PyObjC menu-bar app (alias for `app`)",
    )
    _add_shared_options(parser, default="")
    # SUPPRESS on the subcommand copies: an argparse default would otherwise clobber a value given
    # before the subcommand.
    after = argparse.ArgumentParser(add_help=False)
    _add_shared_options(after, default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("app", help="start the native PyObjC menu-bar status app")
    sub.add_parser("run", help="start the hotkey dictation daemon (default)")
    sub.add_parser("check", parents=[after], help="permission and connectivity self-check")
    sub.add_parser("devices", help="list AVFoundation audio devices")
    agent = sub.add_parser("launchagent", parents=[after], help="manage the login LaunchAgent")
    agent.add_argument("action", choices=["install", "uninstall", "status", "print"])
    agent.add_argument(
        "--app",
        default="",
        help="path to signed Recordian.app executable (e.g. /Applications/Recordian.app/Contents/MacOS/Recordian)",
    )
    sub.add_parser("menubar", parents=[after], help="optional menu-bar status (needs rumps)")
    return parser


def _line(label: str, ok: bool, detail: str) -> str:
    return f"[{'PASS' if ok else 'FAIL'}] {label}: {detail}"


def _config_asr_endpoint() -> str:
    from ..config import ConfigManager

    try:
        payload = ConfigManager.load(Path("~/.config/recordian/hotkey.json").expanduser())
    except Exception:  # noqa: BLE001 - a broken user config must not break the self-check
        return ""
    return str(payload.get("asr_endpoint") or "") if isinstance(payload, dict) else ""


def run_check(*, asr_endpoint: str = "") -> tuple[bool, list[str]]:
    ffmpeg = resolve_ffmpeg_binary()
    lines = [
        f"[INFO] 系统: macOS {platform.mac_ver()[0]} ({platform.machine()})",
        f"[INFO] ffmpeg: {ffmpeg or '未找到（brew install ffmpeg）'}",
    ]
    ok = ffmpeg is not None
    mic = microphone_authorization_status()
    lines.append(_line(LABEL_MIC, mic == "authorized", mic))
    ok = ok and mic == "authorized"
    trusted = accessibility_trusted()
    lines.append(_line(LABEL_ACCESSIBILITY, trusted, "已授权" if trusted else "未授权（无法模拟 ⌘V 上屏）"))
    ok = ok and trusted
    listening = input_monitoring_trusted()
    lines.append(_line(LABEL_INPUT, listening, "已授权" if listening else "未授权（无法监听全局热键）"))
    ok = ok and listening
    try:
        devices = list_audio_devices(ffmpeg) if ffmpeg else []
        lines.append(_line("录音后端", bool(devices), f"{RECORD_BACKEND}, devices={devices or '无'}"))
        ok = ok and bool(devices)
    except Exception as exc:  # noqa: BLE001 - the check must report, never crash
        lines.append(_line("录音后端", False, str(exc)))
        ok = False
    lines.append(f"[INFO] 上屏后端: {COMMIT_BACKEND} (pbcopy/pbpaste + CGEvent ⌘V, 剪贴板自动保存/恢复)")
    lines.append(f"[INFO] 通知后端: {OSAScriptNotifier.backend_name} ({shutil.which('osascript') or '未找到'})")
    try:
        import pynput  # noqa: F401

        lines.append("[PASS] pynput: 已安装")
    except ImportError:
        lines.append("[FAIL] pynput: 未安装（uv pip install -e '.[hotkey]'）")
        ok = False
    if asr_endpoint:
        reached, status, detail = probe_endpoint(asr_endpoint)
        lines.append(_line("ASR 连通性", reached, f"{asr_endpoint} status={status} ({detail})"))
        ok = ok and reached
    else:
        lines.append("[SKIP] ASR 连通性: 未提供 --asr-endpoint")
    lines.append(f"[INFO] LaunchAgent: {launchagent.status()}")
    return ok, lines


_COMMANDS = {"app", "run", "check", "devices", "launchagent", "menubar"}
# Own top-level options and how many values each takes, so a daemon flag is never mistaken for a command.
_OWN_OPTIONS = {"--check": 0, "--menubar": 0, "--asr-endpoint": 1, "--open": 1, "-h": 0, "--help": 0}


def _with_default_run(argv: list[str]) -> list[str]:
    """Insert the implicit ``run`` unless the first non-option token is one of our subcommands.

    Without this, ``recordian-macos --asr-provider http-cloud`` makes argparse read the option's
    value as the subcommand and exit.
    """
    index = 0
    while index < len(argv):
        token = argv[index]
        if token.split("=", 1)[0] in _OWN_OPTIONS:
            index += 1 + _OWN_OPTIONS[token.split("=", 1)[0]]
            continue
        if token in _COMMANDS or token == "-":
            return argv
        return [*argv[:index], "run", *argv[index:]]
    return argv


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = sys.argv[1:] if argv is None else argv
    args, passthrough = parser.parse_known_args(_with_default_run(argv))
    to_open = str(args.open or "")
    if to_open:  # the settings shortcut wins over any subcommand
        return 0 if open_privacy_settings(to_open) else 1
    command = args.command or ("check" if args.check else ("app" if args.menubar else "run"))
    if command == "run":
        # Everything the daemon understands passes through untouched: flags given after `run`, and
        # (no subcommand given) every unknown flag, since the daemon's parser is the one that validates them.
        # An --asr-endpoint given before the subcommand was consumed here, so hand it back rather than drop it.
        forwarded_endpoint = ["--asr-endpoint", str(args.asr_endpoint)] if args.asr_endpoint else []
        sys.argv = [sys.argv[0], *forwarded_endpoint, *passthrough]
    elif command == "app":
        forwarded_endpoint = ["--asr-endpoint", str(args.asr_endpoint)] if args.asr_endpoint else []
        return status_app.run_status_app(daemon_args=[*forwarded_endpoint, *passthrough])
    elif passthrough:
        parser.error(f"unrecognized arguments: {' '.join(passthrough)}")
    if command == "check":
        ok, lines = run_check(asr_endpoint=str(args.asr_endpoint or "") or _config_asr_endpoint())
        print("\n".join(lines))
        return 0 if ok else 1
    if command == "devices":
        ffmpeg = resolve_ffmpeg_binary()
        if ffmpeg is None:
            print("未找到 ffmpeg 可执行文件：请先安装 Homebrew 版 ffmpeg（brew install ffmpeg）", file=sys.stderr)
            return 1
        for index, name in list_audio_devices(ffmpeg):
            print(f"{index}\t{name}")
        return 0
    if command == "launchagent":
        app_exec = str(args.app or "").strip() or None
        if args.action == "print":
            import pprint

            pprint.pprint(launchagent.build_launchagent_plist(app_executable=app_exec))
        elif args.action == "install":
            print(f"installed {launchagent.install(app_executable=app_exec)}")
        elif args.action == "uninstall":
            print("\n".join(launchagent.uninstall()))
        else:
            print(launchagent.status())
        return 0
    if command == "menubar":
        app = menubar.build_app()
        if app is None:
            print(menubar.MISSING_DEPS_MESSAGE, file=sys.stderr)
            return 1
        app.run()
        return 0
    try:
        choose_record_backend(resolve_ffmpeg_binary())
    except RuntimeError as exc:
        print(f"Recordian 无法启动：{exc}", file=sys.stderr)
        return 1
    from .. import hotkey_dictate

    hotkey_dictate.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
