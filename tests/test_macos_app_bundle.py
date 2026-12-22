"""Cross-platform unit and fail-closed negative tests for Recordian macOS App Bundle."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import sysconfig
import threading
from pathlib import Path

import pytest

from recordian.macos import app_bundle, cli, launchagent, permissions, status_app

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestInfoPlistAndRuntimeConfig:
    def test_info_plist_required_fields(self) -> None:
        plist = app_bundle.build_info_plist(version="0.1.2")
        assert plist["CFBundleIdentifier"] == "com.zz8011.recordian"
        assert plist["CFBundleName"] == "Recordian"
        assert plist["CFBundleDisplayName"] == "Recordian"
        assert plist["CFBundleExecutable"] == "Recordian"
        assert plist["CFBundleIconFile"] == "AppIcon"
        assert plist["CFBundlePackageType"] == "APPL"
        assert plist["CFBundleShortVersionString"] == "0.1.2"
        assert plist["CFBundleVersion"] == "0.1.2"
        assert plist["LSUIElement"] is True
        assert plist["NSHighResolutionCapable"] is True
        assert "麦克风" in str(plist["NSMicrophoneUsageDescription"])
        assert str(plist["NSAppleEventsUsageDescription"]).strip()
        # Round-trip XML serialization must be valid plist.
        parsed = plistlib.loads(plistlib.dumps(plist))
        assert parsed == plist

    def test_runtime_config_requires_libpython_and_venv_python(self) -> None:
        cfg = app_bundle.build_runtime_config(
            libpython="/opt/py/libpython3.12.dylib",
            venv_python="/repo/.venv/bin/python",
            working_dir="/repo",
        )
        assert cfg == {
            "libpython": "/opt/py/libpython3.12.dylib",
            "venv_python": "/repo/.venv/bin/python",
            "working_dir": "/repo",
            "entry_module": "recordian.macos.cli",
            "entry_command": "app",
        }
        with pytest.raises(app_bundle.BundleBuildError, match="libpython"):
            app_bundle.build_runtime_config(libpython="", venv_python="/repo/.venv/bin/python")
        with pytest.raises(app_bundle.BundleBuildError, match="venv_python"):
            app_bundle.build_runtime_config(libpython="/opt/py/lib.dylib", venv_python="  ")


class TestSigningIdentitySelection:
    _SAMPLE_SECURITY_OUT = """  1) 1111111111111111111111111111111111111111 "Folia Local Sign"
  2) 2222222222222222222222222222222222222222 "Random Self Cert"
     2 valid identities found
"""

    def test_parse_security_identities(self) -> None:
        ids = app_bundle.parse_security_identities(self._SAMPLE_SECURITY_OUT)
        assert ids == [
            app_bundle.SigningIdentity(sha1="1111111111111111111111111111111111111111", name="Folia Local Sign"),
            app_bundle.SigningIdentity(sha1="2222222222222222222222222222222222222222", name="Random Self Cert"),
        ]

    def test_auto_priority_prefers_developer_id_then_apple_dev_then_folia(self) -> None:
        folia = app_bundle.SigningIdentity("1" * 40, "Folia Local Sign")
        apple = app_bundle.SigningIdentity("2" * 40, "Apple Development: user@example.com (TEAM)")
        devid = app_bundle.SigningIdentity("3" * 40, "Developer ID Application: Personal (TEAM)")
        other = app_bundle.SigningIdentity("4" * 40, "Custom Cert")

        assert app_bundle.select_signing_identity(available_identities=[other, folia]).identity == "Folia Local Sign"
        assert (
            app_bundle.select_signing_identity(available_identities=[other, folia, apple]).identity
            == apple.name
        )
        assert (
            app_bundle.select_signing_identity(available_identities=[other, folia, apple, devid]).identity
            == devid.name
        )

    def test_env_and_cli_override_priority(self) -> None:
        folia = app_bundle.SigningIdentity("1" * 40, "Folia Local Sign")
        other = app_bundle.SigningIdentity("2" * 40, "Custom Cert")
        sel = app_bundle.select_signing_identity(env_identity="Custom Cert", available_identities=[folia, other])
        assert sel == app_bundle.SigningSelection(identity="Custom Cert", is_adhoc=False)
        # Explicit SHA-1 resolves to identity name.
        sel_sha = app_bundle.select_signing_identity(
            requested_identity="2" * 40, env_identity="Folia Local Sign", available_identities=[folia, other]
        )
        assert sel_sha.identity == "Custom Cert"

    def test_fail_closed_when_no_stable_cert_without_allow_adhoc(self) -> None:
        with pytest.raises(app_bundle.SigningError, match="allow-adhoc"):
            app_bundle.select_signing_identity(available_identities=[], allow_adhoc=False)
        # Explicit ad-hoc "-" without --allow-adhoc must also fail closed.
        with pytest.raises(app_bundle.SigningError, match="ad-hoc"):
            app_bundle.select_signing_identity(requested_identity="-", available_identities=[], allow_adhoc=False)
        # Unknown explicit identity must fail closed instead of falling back.
        folia = app_bundle.SigningIdentity("1" * 40, "Folia Local Sign")
        with pytest.raises(app_bundle.SigningError, match="未在钥匙串中找到"):
            app_bundle.select_signing_identity(requested_identity="Missing Cert", available_identities=[folia])

    def test_allow_adhoc_warns_loudly(self) -> None:
        sel = app_bundle.select_signing_identity(available_identities=[], allow_adhoc=True)
        assert sel.identity == "-" and sel.is_adhoc is True and "WARNING" in sel.warning

    def test_codesign_command_omits_hardened_runtime_for_dlopen(self) -> None:
        cmd = app_bundle.build_codesign_command(Path("/Applications/Recordian.app"), identity="Folia Local Sign")
        assert cmd[:4] == ["codesign", "--force", "--sign", "Folia Local Sign"]
        assert "--identifier" in cmd and cmd[cmd.index("--identifier") + 1] == "com.zz8011.recordian"
        assert "--options" not in cmd and "runtime" not in cmd
        verify_cmds = app_bundle.build_verify_commands(Path("/Applications/Recordian.app"))
        assert verify_cmds[0] == ["codesign", "-dv", "--verbose=4", "/Applications/Recordian.app"]
        assert verify_cmds[1] == ["codesign", "--verify", "--deep", "--strict", "/Applications/Recordian.app"]


class TestPermissionStateMachineAndMenu:
    def test_four_state_transitions(self) -> None:
        sm = status_app.StatusStateMachine(
            permissions=status_app.PermissionSnapshot(accessibility=True, input_monitoring=True, microphone="authorized")
        )
        assert sm.status == status_app.STATUS_READY
        assert sm.handle_daemon_event("recording_started") == status_app.STATUS_RECORDING
        assert sm.handle_daemon_event("processing_started") == status_app.STATUS_TRANSCRIBING
        assert sm.handle_daemon_event("result") == status_app.STATUS_READY
        assert sm.handle_daemon_event("recording_started") == status_app.STATUS_RECORDING
        assert sm.handle_daemon_event("error") == status_app.STATUS_READY
        assert sm.handle_daemon_event("stopped") == status_app.STATUS_READY

    @pytest.mark.parametrize(
        ("ax", "im"),
        [
            (False, False),
            (False, True),  # Missing ONLY Accessibility -> MUST NOT be ready
            (True, False),  # Missing ONLY Input Monitoring -> MUST NOT be ready
        ],
    )
    def test_fail_closed_single_missing_permission_never_ready(self, ax: bool, im: bool) -> None:
        perms = status_app.PermissionSnapshot(accessibility=ax, input_monitoring=im, microphone="authorized")
        assert perms.hotkey_ready is False
        sm = status_app.StatusStateMachine(permissions=perms)
        assert sm.status == status_app.STATUS_PERMISSION_NEEDED
        # Even if daemon emits "ready"/"recording_started", missing permission stays PERMISSION_NEEDED.
        assert sm.handle_daemon_event("ready") == status_app.STATUS_PERMISSION_NEEDED
        assert sm.handle_daemon_event("recording_started") == status_app.STATUS_PERMISSION_NEEDED
        assert sm.handle_daemon_event("processing_started") == status_app.STATUS_PERMISSION_NEEDED

    def test_permission_recovery_and_loss_callbacks_fire_on_edges(self) -> None:
        events: list[str] = []
        sm = status_app.StatusStateMachine(
            permissions=status_app.PermissionSnapshot(accessibility=False, input_monitoring=True),
            on_permissions_restored=lambda: events.append("restored"),
            on_permissions_lost=lambda: events.append("lost"),
        )
        # Still missing accessibility -> no callback.
        assert sm.update_permissions(status_app.PermissionSnapshot(False, True)) == status_app.STATUS_PERMISSION_NEEDED
        assert events == []
        # Both granted -> fires restored once.
        assert sm.update_permissions(status_app.PermissionSnapshot(True, True)) == status_app.STATUS_READY
        assert events == ["restored"]
        # Repeated granted poll -> must not fire restored again.
        assert sm.update_permissions(status_app.PermissionSnapshot(True, True)) == status_app.STATUS_READY
        assert events == ["restored"]
        # Lose input monitoring -> transitions to PERMISSION_NEEDED and fires lost.
        assert sm.update_permissions(status_app.PermissionSnapshot(True, False)) == status_app.STATUS_PERMISSION_NEEDED
        assert events == ["restored", "lost"]

    def test_menu_items_include_all_required_entries_and_deep_links(self) -> None:
        perms = status_app.PermissionSnapshot(accessibility=True, input_monitoring=False, microphone="authorized")
        summary = status_app.ConfigSummary(
            hotkey="<alt_r>",
            toggle_hotkey="<cmd_r>",
            asr_provider="http-cloud",
            asr_endpoint="http://127.0.0.1:42100/v1/audio/transcriptions",
        )
        items = status_app.build_menu_items(status=status_app.STATUS_PERMISSION_NEEDED, perms=perms, summary=summary)
        info_items = [item for item in items if item.kind == "info"]
        assert all(not item.enabled for item in info_items)
        assert "缺少权限" in info_items[0].title
        assert "辅助功能 ✓" in info_items[1].title and "输入监控 ✗" in info_items[1].title
        assert "<alt_r>" in info_items[2].title and "<cmd_r>" in info_items[2].title
        assert "http://127.0.0.1:42100/v1/audio/transcriptions" in info_items[3].title

        actions = {item.action_id: item for item in items if item.kind == "action"}
        assert actions["open_accessibility"].url == permissions.PRIVACY_SETTINGS_URLS["accessibility"]
        assert actions["open_accessibility"].url.endswith("Privacy_Accessibility")
        assert actions["open_input"].url.endswith("Privacy_ListenEvent")
        assert actions["open_mic"].url.endswith("Privacy_Microphone")
        assert actions["open_logs"].title == "查看运行日志"
        assert actions["reload"].title == "重载服务"
        assert actions["quit"].title == "退出 Recordian"


class TestConfigSummaryRedaction:
    def test_redacts_secrets_and_url_credentials(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "hotkey.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "hotkey": "<alt_r>",
                    "toggle_hotkey": "<cmd_r>",
                    "asr_provider": "http-cloud",
                    "asr_endpoint": "https://user:supersecret@asr.example.com:8443/v1/audio/transcriptions?api_key=sk-LEAK123&token=tok-LEAK&lang=zh",
                    "asr_api_key": "sk-MUST-NOT-APPEAR",
                    "refine_api_key": "sk-REFINE-MUST-NOT-APPEAR",
                    "token": "raw-token-secret",
                    "password": "my-password",
                }
            ),
            encoding="utf-8",
        )
        summary = status_app.load_config_summary(cfg_path)
        assert summary.hotkey == "<alt_r>"
        assert summary.toggle_hotkey == "<cmd_r>"
        assert summary.asr_provider == "http-cloud"
        assert summary.asr_endpoint == "https://asr.example.com:8443/v1/audio/transcriptions?lang=zh"
        rendered = "\n".join(
            item.title
            for item in status_app.build_menu_items(
                status=status_app.STATUS_READY,
                perms=status_app.PermissionSnapshot(True, True, "authorized"),
                summary=summary,
            )
        )
        for leak in ("supersecret", "user:", "sk-LEAK123", "tok-LEAK", "sk-MUST-NOT-APPEAR", "sk-REFINE", "raw-token-secret", "my-password"):
            assert leak not in rendered

    def test_missing_or_corrupt_config_degrades_gracefully(self, tmp_path: Path) -> None:
        assert status_app.load_config_summary(tmp_path / "missing.json").hotkey == "<alt_r>"
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        assert status_app.load_config_summary(bad).asr_endpoint == "配置异常"


class TestLaunchAgentAppBundle:
    def test_app_bundle_plist_uses_mach_o_and_successful_exit_false(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(launchagent.Path, "home", lambda: tmp_path)
        plist = launchagent.build_launchagent_plist(
            app_executable=app_bundle.DEFAULT_APP_EXECUTABLE,
            venv_bin=Path("/repo/.venv/bin"),
        )
        assert plist["Label"] == "com.recordian.macos"
        assert plist["ProgramArguments"] == ["/Applications/Recordian.app/Contents/MacOS/Recordian", "app"]
        assert plist["KeepAlive"] == {"SuccessfulExit": False}
        assert plist["RunAtLoad"] is True
        assert str(plist["StandardErrorPath"]).endswith("Library/Logs/recordian-macos.log")
        assert str(plist["StandardOutPath"]).endswith("Library/Logs/recordian-macos.log")
        assert str(plist["EnvironmentVariables"]["PATH"]).startswith("/repo/.venv/bin:")


class TestInProcessDaemonController:
    def test_start_reload_stop_lifecycle(self) -> None:
        events: list[str] = []
        started = threading.Event()
        runs = 0

        def _fake_runner(*, argv, stop_event, on_event, install_signal_handlers) -> None:
            nonlocal runs
            runs += 1
            assert install_signal_handlers is False
            on_event({"event": "ready"})
            started.set()
            stop_event.wait(timeout=5.0)

        ctrl = status_app.InProcessDaemonController(on_event=lambda p: events.append(str(p.get("event"))), runner=_fake_runner)
        assert ctrl.start() is True
        assert started.wait(timeout=2.0)
        assert ctrl.start() is False  # idempotent single instance
        # Reload with missing permissions stops without restarting.
        assert ctrl.reload(permissions_granted=False) is False
        assert ctrl.is_running() is False
        # Reload with permissions restarts cleanly.
        assert ctrl.reload(permissions_granted=True) is True
        ctrl.stop()
        assert ctrl.is_running() is False
        assert runs == 2 and "ready" in events and "stopped" in events


class TestNativeLauncherAndScripts:
    def test_launcher_source_uses_pyconfig_dlopen_without_shell_wrapper(self) -> None:
        src = (REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c").read_text(encoding="utf-8")
        for token in (
            "dlopen(",
            "PyConfig_InitPythonConfig",
            "Py_InitializeFromConfig",
            "Py_RunMain",
            "config.program_name",
            "runtime.json",
            "RECORDIAN_LIBPYTHON",
            "RECORDIAN_VENV_PYTHON",
            "-psn_",
            "_NSGetExecutablePath",
        ):
            assert token in src, f"Missing required launcher token: {token}"
        assert "#!/bin/sh" not in src and "#!/bin/bash" not in src

    @pytest.mark.skipif(not shutil.which("clang"), reason="clang not installed")
    def test_launcher_compiles_cleanly_with_clang_if_headers_present(self, tmp_path: Path) -> None:
        inc = sysconfig.get_path("include")
        if not inc or not (Path(inc) / "Python.h").exists():
            pytest.skip("Python.h headers not present")
        out_bin = tmp_path / "Recordian"
        cmd = app_bundle.build_launcher_compile_cmd(
            source_c=REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c",
            output_bin=out_bin,
            python_include=Path(inc),
            clang_bin=shutil.which("clang") or "clang",
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        assert out_bin.exists() and os.access(out_bin, os.X_OK)

    def test_install_script_safety_and_domain_isolation(self) -> None:
        script = (REPO_ROOT / "scripts" / "macos" / "install_app.sh").read_text(encoding="utf-8")
        assert "set -euo pipefail" in script
        assert "chmod 700" in script
        assert "codesign -dv --verbose=4" in script
        assert "codesign --verify --deep --strict" in script
        assert "ditto" in script
        assert "build_launchagent_plist" in script
        # Check domain isolation: zero wonderx references in new macOS app files.
        for path in (
            REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c",
            REPO_ROOT / "src" / "recordian" / "macos" / "app_bundle.py",
            REPO_ROOT / "src" / "recordian" / "macos" / "status_app.py",
            REPO_ROOT / "scripts" / "macos" / "build_app.py",
            REPO_ROOT / "scripts" / "macos" / "install_app.sh",
        ):
            assert "wonderx" not in path.read_text(encoding="utf-8").lower(), f"Domain leak in {path}"


class TestCliAppDispatch:
    def test_app_subcommand_and_menubar_flag_dispatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[list[str]] = []
        monkeypatch.setattr(
            cli.status_app,
            "run_status_app",
            lambda *, daemon_args=None, **_k: seen.append(list(daemon_args or [])) or 0,
        )
        assert cli.main(["app"]) == 0
        assert cli.main(["--menubar"]) == 0
        assert cli.main(["app", "--asr-endpoint", "http://asr.invalid:8000", "--hotkey", "<alt_r>"]) == 0
        assert seen == [
            [],
            [],
            ["--asr-endpoint", "http://asr.invalid:8000", "--hotkey", "<alt_r>"],
        ]

    def test_launchagent_print_with_app_flag(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["launchagent", "print", "--app", "/Applications/Recordian.app/Contents/MacOS/Recordian"]) == 0
        out = capsys.readouterr().out
        assert "/Applications/Recordian.app/Contents/MacOS/Recordian" in out
        assert "SuccessfulExit" in out

    def test_status_app_refuses_non_darwin_cleanly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        assert status_app.run_status_app() == 1
