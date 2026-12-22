"""Cross-platform unit and fail-closed negative tests for Recordian macOS App Bundle."""

from __future__ import annotations

import json
import logging
import os
import plistlib
import shutil
import subprocess
import sys
import sysconfig
import threading
from pathlib import Path
from types import SimpleNamespace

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

    def test_codesign_command_uses_hardened_runtime_and_minimal_entitlements(self) -> None:
        ent = app_bundle.build_entitlements_plist()
        assert ent["com.apple.security.cs.disable-library-validation"] is True
        assert ent["com.apple.security.device.audio-input"] is True
        # DYLD_* injection MUST remain blocked.
        assert "com.apple.security.cs.allow-dyld-environment-variables" not in ent

        ent_path = Path("/tmp/entitlements.plist")
        cmd = app_bundle.build_codesign_command(
            Path("/Applications/Recordian.app"),
            identity="Folia Local Sign",
            entitlements_path=ent_path,
        )
        assert cmd[:4] == ["codesign", "--force", "--sign", "Folia Local Sign"]
        assert "--identifier" in cmd and cmd[cmd.index("--identifier") + 1] == "com.zz8011.recordian"
        assert "--options" in cmd and cmd[cmd.index("--options") + 1] == "runtime"
        assert "--entitlements" in cmd and cmd[cmd.index("--entitlements") + 1] == str(ent_path)

        # Ad-hoc builds omit Hardened Runtime & entitlements.
        adhoc_cmd = app_bundle.build_codesign_command(Path("/Applications/Recordian.app"), identity="-")
        assert "--options" not in adhoc_cmd and "--entitlements" not in adhoc_cmd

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
        # Error and stopped MUST NOT masquerade as STATUS_READY (P1-3).
        assert sm.handle_daemon_event("error", error="lock busy") == status_app.STATUS_ERROR
        assert sm.last_error == "lock busy"
        # Trailing "stopped" emitted by daemon finally must preserve STATUS_ERROR.
        assert sm.handle_daemon_event("stopped") == status_app.STATUS_ERROR
        assert sm.last_error == "lock busy"
        # Reload recovery clears error back to READY.
        assert sm.handle_daemon_event("ready") == status_app.STATUS_READY
        assert sm.last_error == ""
        # Clean stop without prior error enters STATUS_STOPPED (never STATUS_READY).
        assert sm.handle_daemon_event("stopped") == status_app.STATUS_STOPPED

    def test_error_and_stopped_menu_rendering(self) -> None:
        perms = status_app.PermissionSnapshot(accessibility=True, input_monitoring=True, microphone="authorized")
        summary = status_app.ConfigSummary(hotkey="<alt_r>", toggle_hotkey="<cmd_r>")
        assert "error" in str(status_app.STATUS_LABELS[status_app.STATUS_ERROR]).lower() or "异常" in status_app.STATUS_LABELS[status_app.STATUS_ERROR]
        err_items = status_app.build_menu_items(
            status=status_app.STATUS_ERROR,
            perms=perms,
            summary=summary,
            error_detail="hotkey_dictate already running",
        )
        err_titles = [item.title for item in err_items if item.kind == "info"]
        assert any("异常" in t for t in err_titles)
        assert any("hotkey_dictate already running" in t for t in err_titles)
        assert not any("就绪" in t for t in err_titles)

        stopped_items = status_app.build_menu_items(
            status=status_app.STATUS_STOPPED,
            perms=perms,
            summary=summary,
        )
        stopped_titles = [item.title for item in stopped_items if item.kind == "info"]
        assert any("已停止" in t for t in stopped_titles)
        assert not any("就绪" in t for t in stopped_titles)

    def test_appkit_delegate_and_terminate_hook_wired(self) -> None:
        src = (REPO_ROOT / "src" / "recordian" / "macos" / "status_app.py").read_text(encoding="utf-8")
        assert "app.setDelegate_(delegate)" in src
        assert "def applicationWillTerminate_(" in src

    def test_pyobjc13_init_and_selector_compatibility_static(self) -> None:
        """Guard against PyObjC 13.1 NSObject.init(self) TypeError and BadPrototypeError."""
        import ast

        src = (REPO_ROOT / "src" / "recordian" / "macos" / "status_app.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        assert not any(
            isinstance(n, ast.Import) and any(a.name in {"objc", "AppKit", "Foundation"} for a in n.names)
            for n in tree.body
        ), "PyObjC modules must remain lazily imported for Linux/CI safety"
        nodes = list(ast.walk(tree))
        for n in nodes:
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "init":
                o = n.func.value
                assert not (isinstance(o, ast.Name) and o.id == "NSObject")
                assert not (isinstance(o, ast.Attribute) and o.attr == "NSObject" and isinstance(o.value, ast.Name) and o.value.id == "Foundation")

        cls = next(n for n in nodes if isinstance(n, ast.ClassDef) and n.name == "_RecordianMenuDelegate")
        init_fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "init")
        assert any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "init"
            and isinstance(n.func.value, ast.Call) and isinstance(n.func.value.func, ast.Attribute)
            and n.func.value.func.attr == "super" and isinstance(n.func.value.func.value, ast.Name) and n.func.value.func.value.id == "objc"
            for n in ast.walk(init_fn)
        )

        selectors: dict[str, int] = {}
        for fn in (m for m in cls.body if isinstance(m, ast.FunctionDef)):
            if any(isinstance(d, ast.Attribute) and d.attr == "python_method" for d in fn.decorator_list):
                continue
            assert not fn.name.startswith("_"), f"Helper {fn.name} requires @objc.python_method"
            assert fn.name.count("_") == len(fn.args.args) - 1, f"Bad selector arity: {fn.name}"
            selectors[fn.name.replace("_", ":")] = len(fn.args.args) - 1

        referenced: list[str] = []
        for n in nodes:
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                idx = {"performSelectorOnMainThread_withObject_waitUntilDone_": 0,
                       "scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_": 2}.get(n.func.attr)
                if idx is not None and len(n.args) > idx and isinstance(arg := n.args[idx], ast.Constant):
                    referenced.append(str(arg.value))
            elif isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "action_map" for t in n.targets):
                assert isinstance(n.value, ast.Dict)
                referenced.extend(str(v.value) for v in n.value.values if isinstance(v, ast.Constant))
        assert referenced and all(s in selectors and s.count(":") == selectors[s] for s in referenced)

        sig_fn = next(n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == "_signal_handler")
        assert not any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "performSelectorOnMainThread_withObject_waitUntilDone_"
            for n in ast.walk(sig_fn)
        )

    def test_run_appkit_loop_uses_objc_super_and_defers_signal_shutdown(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Simulate PyObjC 13.1 rejecting NSObject.init(self) and verify deferred signal shutdown."""
        from types import SimpleNamespace

        events: list[str] = []
        handlers: dict[int, object] = {}
        timer: dict[str, object] = {}

        class _FakeNSObject:
            alloc = classmethod(lambda cls: object.__new__(cls))
            def init(self): raise TypeError("Need 0 arguments, got 1")

        class _FakeMenu:
            alloc = classmethod(lambda cls: cls())
            init = lambda self: self  # noqa: E731
            setDelegate_ = removeAllItems = addItem_ = lambda self, *_a: None  # noqa: E731

        class _FakeItem(_FakeMenu):
            separatorItem = staticmethod(lambda: _FakeItem())
            initWithTitle_action_keyEquivalent_ = lambda self, *_a: self  # noqa: E731
            setTarget_ = setEnabled_ = setSubmenu_ = setState_ = setRepresentedObject_ = lambda self, *_a: None  # noqa: E731

        def _fake_super_init(obj: object) -> object:
            events.append("objc.super.init")
            return obj

        def _fake_run() -> None:
            handlers[15](15, None)  # type: ignore[operator]
            assert "app.terminate" not in events
            getattr(timer["target"], str(timer["sel"]).replace(":", "_"))(None)

        btn = SimpleNamespace(setImage_=lambda *_: None, setTitle_=lambda *_: None, setToolTip_=lambda *_: None)
        si = SimpleNamespace(_menu=None, button=lambda: btn)
        si.menu, si.setMenu_ = (lambda: si._menu), (lambda m: setattr(si, "_menu", m))
        fake_app = SimpleNamespace(setActivationPolicy_=lambda _p: None, setDelegate_=lambda d: timer.update(delegate=d), terminate_=lambda _s: events.append("app.terminate"), run=_fake_run)
        fake_timer = SimpleNamespace(invalidate=lambda: events.append("timer.invalidate"))
        monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(NSObject=_FakeNSObject, NSMakeSize=lambda w, h: (w, h), NSTimer=SimpleNamespace(scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_=lambda _i, t, s, _u, _r: timer.update(target=t, sel=s) or fake_timer)))
        monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSApplication=SimpleNamespace(sharedApplication=lambda: fake_app), NSApplicationActivationPolicyAccessory=1, NSStatusBar=SimpleNamespace(systemStatusBar=lambda: SimpleNamespace(statusItemWithLength_=lambda _l: si)), NSVariableStatusItemLength=-1, NSMenu=_FakeMenu, NSMenuItem=_FakeItem))
        monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(super=lambda _c, o: SimpleNamespace(init=lambda: _fake_super_init(o))))
        monkeypatch.setattr(status_app.signal, "signal", lambda sig, fn: handlers.__setitem__(int(sig), fn))
        monkeypatch.setattr(status_app, "probe_permissions", lambda: status_app.PermissionSnapshot(False, False, "denied"))
        monkeypatch.delenv("RECORDIAN_APP_BUNDLE", raising=False)
        assert status_app._run_appkit_loop(config_path=tmp_path / "hotkey.json", log_path=tmp_path / "app.log", daemon_args=[], poll_interval_s=2.0) == 0
        assert events == ["objc.super.init", "app.terminate", "timer.invalidate"]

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
            permissions=status_app.PermissionSnapshot(accessibility=False, input_monitoring=True, microphone="authorized"),
            on_permissions_restored=lambda: events.append("restored"),
            on_permissions_lost=lambda: events.append("lost"),
        )
        # Still missing accessibility -> no callback.
        assert (
            sm.update_permissions(status_app.PermissionSnapshot(False, True, "authorized"))
            == status_app.STATUS_PERMISSION_NEEDED
        )
        assert events == []
        # Both granted -> fires restored once.
        assert sm.update_permissions(status_app.PermissionSnapshot(True, True, "authorized")) == status_app.STATUS_READY
        assert events == ["restored"]
        # Repeated granted poll -> must not fire restored again.
        assert sm.update_permissions(status_app.PermissionSnapshot(True, True, "authorized")) == status_app.STATUS_READY
        assert events == ["restored"]
        # Lose input monitoring -> transitions to PERMISSION_NEEDED and fires lost.
        assert sm.update_permissions(status_app.PermissionSnapshot(True, False, "authorized")) == status_app.STATUS_PERMISSION_NEEDED
        assert events == ["restored", "lost"]

    def test_mic_not_determined_blocks_ready_and_recovers_without_restart(self) -> None:
        """mic not_determined gates the daemon; the authorized edge auto-starts it (no kill/restart)."""
        events: list[str] = []
        sm = status_app.StatusStateMachine(
            permissions=status_app.PermissionSnapshot(True, True, "not_determined"),
            on_permissions_restored=lambda: events.append("restored"),
            on_permissions_lost=lambda: events.append("lost"),
        )
        # 辅助功能+输入监控已授权但麦克风未授权：绝不 ready，也绝不误报「未检测到麦克风设备」。
        assert sm.status == status_app.STATUS_PERMISSION_NEEDED
        assert sm.handle_daemon_event("ready") == status_app.STATUS_PERMISSION_NEEDED
        assert sm.handle_daemon_event("recording_started") == status_app.STATUS_PERMISSION_NEEDED
        assert sm.last_error == ""
        assert "未检测到麦克风设备" not in status_app.mic_permission_blocker("not_determined")
        # 用户在原生弹窗点「允许」-> authorized 边沿触发 restored（守护线程自动拉起）。
        assert sm.update_permissions(status_app.PermissionSnapshot(True, True, "authorized")) == status_app.STATUS_READY
        assert events == ["restored"]
        # 麦克风被撤权 -> 边沿触发 lost，守护线程暂停。
        assert sm.update_permissions(status_app.PermissionSnapshot(True, True, "denied")) == status_app.STATUS_PERMISSION_NEEDED
        assert events == ["restored", "lost"]

    @pytest.mark.parametrize("mic_status", ["not_determined", "denied", "restricted"])
    def test_mic_blocked_menu_never_claims_no_mic_and_offers_prompt(self, mic_status: str) -> None:
        perms = status_app.PermissionSnapshot(True, True, mic_status)
        items = status_app.build_menu_items(
            status=status_app.STATUS_PERMISSION_NEEDED, perms=perms, summary=status_app.ConfigSummary()
        )
        titles = "\n".join(item.title for item in items)
        blocker = status_app.mic_permission_blocker(mic_status)
        assert blocker and blocker in titles
        # 负测：绝不误报「未检测到麦克风设备」。
        assert "未检测到麦克风设备" not in titles
        actions = {item.action_id: item for item in items if item.kind == "action"}
        expected_title = "请求麦克风权限" if mic_status == "not_determined" else "打开麦克风设置"
        assert actions["open_mic"].title == expected_title

    def test_mic_authorized_menu_has_no_blocker(self) -> None:
        perms = status_app.PermissionSnapshot(True, True, "authorized")
        items = status_app.build_menu_items(status=status_app.STATUS_READY, perms=perms, summary=status_app.ConfigSummary())
        flat: list[status_app.MenuItemSpec] = []
        for item in items:
            flat.append(item)
            flat.extend(item.children)
        assert status_app.mic_permission_blocker("authorized") == ""
        assert not any("待授权麦克风" in item.title or "麦克风权限被拒绝" in item.title for item in flat)
        # Top-level stays clean when ready; permission links live inside 权限与诊断 submenu.
        assert not any(item.action_id == "open_mic" for item in items)
        actions = {item.action_id: item for item in flat if item.kind == "action"}
        assert actions["open_mic"].title == "打开麦克风设置"

    def test_poll_edge_auto_requests_mic_exactly_once_then_recovers(self) -> None:
        """P2 负测：启动时 hotkey 未就绪不弹窗；hotkey 就绪边沿补弹恰好 1 次；授权后自动恢复。"""
        requests: list[str] = []

        def _fake_probe(hotkey_ready: bool, microphone: str) -> status_app.PermissionSnapshot:
            return status_app.PermissionSnapshot(hotkey_ready, hotkey_ready, microphone)

        # 启动快照：hotkey 未就绪 + mic not_determined -> 启动块不弹窗。
        perms = _fake_probe(False, "not_determined")
        assert perms.hotkey_ready is False

        # 轮询边沿判定：纯函数驱动，恰好一次。
        assert status_app.should_auto_request_mic(
            hotkey_ready=False, microphone="not_determined", auto_requested=False
        ) is False
        assert status_app.should_auto_request_mic(
            hotkey_ready=True, microphone="not_determined", auto_requested=False
        ) is True
        requests.append("fired")
        # 已弹过 / 麦克风已定（denied）/ hotkey 又丢失：绝不重复弹。
        assert status_app.should_auto_request_mic(
            hotkey_ready=True, microphone="not_determined", auto_requested=True
        ) is False
        assert status_app.should_auto_request_mic(
            hotkey_ready=True, microphone="denied", auto_requested=False
        ) is False
        assert status_app.should_auto_request_mic(
            hotkey_ready=False, microphone="not_determined", auto_requested=False
        ) is False
        assert requests == ["fired"]

        # 允许后状态机自动恢复拉起守护线程（既有 restored 边沿契约）。
        events: list[str] = []
        sm = status_app.StatusStateMachine(
            permissions=status_app.PermissionSnapshot(True, True, "not_determined"),
            on_permissions_restored=lambda: events.append("restored"),
            on_permissions_lost=lambda: events.append("lost"),
        )
        assert sm.update_permissions(status_app.PermissionSnapshot(True, True, "authorized")) == status_app.STATUS_READY
        assert events == ["restored"]

    def test_open_mic_prompt_true_never_opens_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened: list[str] = []
        monkeypatch.setattr(status_app.permissions, "open_privacy_settings", lambda kind: opened.append(kind) or True)
        result = status_app.run_mic_permission_prompt(
            microphone="not_determined",
            request=lambda: permissions.MIC_REQUEST_REQUESTED,
        )
        assert result == "prompted"
        assert opened == []  # 弹窗成功绝不误跳系统设置

    def test_open_mic_prompt_false_falls_back_to_settings_with_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """M7-openmic-wiring 负测：AVFoundation 缺失导致请求失败时，必须告警并回退系统设置。"""
        opened: list[str] = []
        monkeypatch.setattr(status_app.permissions, "open_privacy_settings", lambda kind: opened.append(kind) or True)
        # logging_config 会把 "recordian" logger 的 propagate 置 False，caplog 依赖 root 传播
        # 会丢记录：直接向目标 logger 挂 handler，保证任何全局日志配置下都能断言。
        status_app.logger.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.WARNING, logger="recordian.macos.status_app"):
                result = status_app.run_mic_permission_prompt(
                microphone="not_determined",
                request=lambda: permissions.MIC_REQUEST_UNAVAILABLE,
            )
        finally:
            status_app.logger.removeHandler(caplog.handler)
        assert result == "settings"
        assert opened == ["mic"]
        assert any("回退" in rec.message for rec in caplog.records)

    @pytest.mark.parametrize("mic_status", ["denied", "restricted"])
    def test_open_mic_denied_goes_straight_to_settings(
        self, monkeypatch: pytest.MonkeyPatch, mic_status: str
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(status_app.permissions, "open_privacy_settings", lambda kind: opened.append(kind) or True)
        result = status_app.run_mic_permission_prompt(
            microphone=mic_status, request=lambda: permissions.MIC_REQUEST_REQUESTED
        )
        assert result == "settings"
        assert opened == ["mic"]

    def test_pyobjc_avfoundation_dependency_declared(self) -> None:
        """契约测试：防止未来误删 AVFoundation 依赖声明（实机曾因此静默死锁）。"""
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        assert "pyobjc-framework-AVFoundation" in pyproject
        assert "pyobjc-framework-Cocoa" in pyproject
        assert "macos =" in pyproject

    def test_install_script_fail_closed_precheck_for_avfoundation(self) -> None:
        script = (REPO_ROOT / "scripts" / "macos" / "install_app.sh").read_text(encoding="utf-8")
        assert "import AppKit, AVFoundation" in script
        assert "uv pip install -e '.[macos]'" in script
        # 负测：探测命令在缺 AVFoundation 的解释器上必须非 0 退出（fail-closed 语义实跑）。
        probe = "import AppKit, AVFoundation"
        if sys.platform != "darwin":
            bad = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
            assert bad.returncode != 0, "非 darwin 解释器应缺 AVFoundation，预检必须红"
        good = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, types; sys.modules['AppKit']=types.ModuleType('AppKit');"
                "sys.modules['AVFoundation']=types.ModuleType('AVFoundation');" + probe,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert good.returncode == 0, good.stderr

class TestMenuDelegateRealDrive:
    """直接构造 delegate 并实调 pollTimer_/openMic_（杀 M5/M6 轮询/菜单接线变异）。"""

    @staticmethod
    def _build(
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        probe_seq: list[status_app.PermissionSnapshot],
        request_outcomes: list[str],
    ):
        probe_iter = iter(probe_seq)
        outcome_iter = iter(request_outcomes)
        calls = {"request": 0}

        def _fake_request(_cb: object) -> str:
            calls["request"] += 1
            return next(outcome_iter)

        monkeypatch.setattr(status_app.permissions, "request_microphone_permission", _fake_request)
        monkeypatch.setattr(status_app, "probe_permissions", lambda: next(probe_iter))

        class _FakeNSObject:
            @classmethod
            def alloc(cls) -> _FakeNSObject:
                return cls()

            def init(self) -> _FakeNSObject:
                return self

        appkit = status_app._AppKitModules(
            appkit=SimpleNamespace(),
            foundation=SimpleNamespace(NSObject=_FakeNSObject),
            objc=SimpleNamespace(super=super),
        )
        lifecycle: list[str] = []
        sm = status_app.StatusStateMachine(
            permissions=status_app.PermissionSnapshot(False, False, "not_determined"),
            on_permissions_restored=lambda: lifecycle.append("restored"),
            on_permissions_lost=lambda: lifecycle.append("lost"),
        )
        controller = SimpleNamespace(
            reload=lambda *, permissions_granted: lifecycle.append(f"reload:{permissions_granted}") or True,
            stop=lambda: lifecycle.append("stop"),
            start=lambda: lifecycle.append("start") or True,
            is_running=lambda: False,
        )
        handle = status_app.create_menu_delegate(
            appkit=appkit,
            state_machine=sm,
            controller=controller,
            status_item=SimpleNamespace(button=lambda: None, menu=lambda: SimpleNamespace()),
            loaded_images={},
            config_path=tmp_path / "hotkey.json",
            log_path=tmp_path / "app.log",
            app=SimpleNamespace(terminate_=lambda *_a: None),
        )
        handle.delegate.refreshUI_ = lambda *_a, **_k: None
        return handle, calls, lifecycle

    def test_polltimer_auto_requests_once_on_hotkey_ready_edge_then_recovers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        handle, calls, lifecycle = self._build(
            monkeypatch,
            tmp_path,
            probe_seq=[
                status_app.PermissionSnapshot(True, True, "not_determined"),  # poll 1：边沿
                status_app.PermissionSnapshot(True, True, "not_determined"),  # poll 2：不重复
                status_app.PermissionSnapshot(True, True, "authorized"),  # poll 3：恢复
            ],
            request_outcomes=["requested"],
        )
        handle.delegate.pollTimer_(None)
        assert calls["request"] == 1
        handle.delegate.pollTimer_(None)
        assert calls["request"] == 1  # 恰好一次，绝不连弹
        handle.delegate.pollTimer_(None)
        assert calls["request"] == 1
        assert lifecycle == ["restored"]  # 授权后 restored 边沿触发（拉起守护线程由 run loop 回调完成）

    def test_polltimer_unavailable_stops_retry_spin(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog) -> None:
        handle, calls, _lifecycle = self._build(
            monkeypatch,
            tmp_path,
            probe_seq=[
                status_app.PermissionSnapshot(True, True, "not_determined"),
                status_app.PermissionSnapshot(True, True, "not_determined"),
                status_app.PermissionSnapshot(True, True, "not_determined"),
            ],
            request_outcomes=["unavailable"],
        )
        status_app.logger.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.WARNING, logger="recordian.macos.status_app"):
                for _ in range(3):
                    handle.delegate.pollTimer_(None)
        finally:
            status_app.logger.removeHandler(caplog.handler)
        assert calls["request"] == 1  # 不可用即停，绝不每 2s 空转重试
        assert any("停止自动重试" in rec.message for rec in caplog.records)

    def test_openmic_not_determined_requested_never_opens_settings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(status_app.permissions, "open_privacy_settings", lambda kind: opened.append(kind) or True)
        handle, calls, _lifecycle = self._build(
            monkeypatch,
            tmp_path,
            probe_seq=[status_app.PermissionSnapshot(True, True, "not_determined")],
            request_outcomes=["requested"],
        )
        handle.delegate.openMic_(None)
        assert calls["request"] == 1
        assert opened == []  # 弹窗成功绝不误跳系统设置

    def test_openmic_not_determined_unavailable_falls_back_with_warning(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(status_app.permissions, "open_privacy_settings", lambda kind: opened.append(kind) or True)
        handle, calls, _lifecycle = self._build(
            monkeypatch,
            tmp_path,
            probe_seq=[status_app.PermissionSnapshot(True, True, "not_determined")],
            request_outcomes=["unavailable"],
        )
        status_app.logger.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.WARNING, logger="recordian.macos.status_app"):
                handle.delegate.openMic_(None)
        finally:
            status_app.logger.removeHandler(caplog.handler)
        assert calls["request"] == 1
        assert opened == ["mic"]  # 必调系统设置回退，消灭死按钮
        assert any("回退" in rec.message for rec in caplog.records)

    def test_openmic_denied_goes_straight_to_settings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(status_app.permissions, "open_privacy_settings", lambda kind: opened.append(kind) or True)
        handle, calls, _lifecycle = self._build(
            monkeypatch,
            tmp_path,
            probe_seq=[status_app.PermissionSnapshot(True, True, "denied")],
            request_outcomes=[],
        )
        handle.delegate.openMic_(None)
        assert calls["request"] == 0  # denied 绝不触发弹窗
        assert opened == ["mic"]

    def test_openmic_in_progress_does_not_open_settings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """in-flight（用户刚点过、弹窗已在上屏）时绝不误跳系统设置。"""
        opened: list[str] = []
        monkeypatch.setattr(status_app.permissions, "open_privacy_settings", lambda kind: opened.append(kind) or True)
        handle, calls, _lifecycle = self._build(
            monkeypatch,
            tmp_path,
            probe_seq=[status_app.PermissionSnapshot(True, True, "not_determined")],
            request_outcomes=["in_progress"],
        )
        handle.delegate.openMic_(None)
        assert calls["request"] == 1
        assert opened == []


    def test_menu_items_include_all_required_entries_and_deep_links(self) -> None:
        perms = status_app.PermissionSnapshot(accessibility=True, input_monitoring=False, microphone="authorized")
        summary = status_app.ConfigSummary(
            hotkey="<alt_r>",
            toggle_hotkey="<cmd_r>",
            asr_provider="http-cloud",
            asr_endpoint="http://127.0.0.1:42100/v1/audio/transcriptions",
        )
        items = status_app.build_menu_items(status=status_app.STATUS_PERMISSION_NEEDED, perms=perms, summary=summary)
        # Missing permission promotes alert banner + missing action to the top level.
        top_info = [item for item in items if item.kind == "info"]
        assert all(not item.enabled for item in top_info)
        assert any("缺少必要权限" in item.title for item in top_info)
        assert any("缺少权限" in item.title for item in top_info)
        top_actions = {item.action_id: item for item in items if item.kind == "action"}
        assert top_actions["open_input"].url.endswith("Privacy_ListenEvent")
        assert top_actions["quit"].title == "退出"

        # All macOS diagnostics & privacy links are converged inside 权限与诊断 submenu.
        diag = next(item for item in items if item.kind == "submenu" and item.title == "权限与诊断")
        diag_info = [item for item in diag.children if item.kind == "info"]
        assert "辅助功能 ✓" in diag_info[0].title and "输入监控 ✗" in diag_info[0].title
        assert "<alt_r>" in diag_info[1].title and "<cmd_r>" in diag_info[1].title
        assert "http://127.0.0.1:42100/v1/audio/transcriptions" in diag_info[2].title
        diag_actions = {item.action_id: item for item in diag.children if item.kind == "action"}
        assert diag_actions["open_accessibility"].url == permissions.PRIVACY_SETTINGS_URLS["accessibility"]
        assert diag_actions["open_accessibility"].url.endswith("Privacy_Accessibility")
        assert diag_actions["open_input"].url.endswith("Privacy_ListenEvent")
        assert diag_actions["open_mic"].url.endswith("Privacy_Microphone")
        assert diag_actions["open_logs"].title == "查看运行日志"
        assert diag_actions["reload"].title == "重载服务"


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
        built_items = status_app.build_menu_items(
            status=status_app.STATUS_READY,
            perms=status_app.PermissionSnapshot(True, True, "authorized"),
            summary=summary,
        )
        all_titles: list[str] = []
        for item in built_items:
            all_titles.append(item.title)
            all_titles.extend(child.title for child in item.children)
        rendered = "\n".join(all_titles)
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

    def test_nonzero_system_exit_reports_error_and_not_ready(self) -> None:
        sm = status_app.StatusStateMachine(
            permissions=status_app.PermissionSnapshot(accessibility=True, input_monitoring=True, microphone="authorized")
        )
        done = threading.Event()

        def _on_event(payload: dict[str, object]) -> None:
            name = str(payload.get("event", ""))
            sm.handle_daemon_event(name, error=str(payload.get("error", "")))
            if name == "stopped":
                done.set()

        def _conflict_runner(**_kwargs) -> None:
            raise SystemExit(1)

        ctrl = status_app.InProcessDaemonController(on_event=_on_event, runner=_conflict_runner)
        assert ctrl.start() is True
        assert done.wait(timeout=2.0)
        ctrl.stop()
        assert sm.status == status_app.STATUS_ERROR
        assert "exit=1" in sm.last_error

    def test_external_stop_event_drains_via_exit_daemon(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from recordian import hotkey_dictate

        cfg_path = tmp_path / "hotkey.json"
        cfg_path.write_text("{}", encoding="utf-8")
        ext_stop = threading.Event()
        ext_stop.set()
        drained: list[str] = []
        listener_stopped: list[str] = []

        class _FakeListener:
            def __init__(self, **_kwargs) -> None:
                pass

            def __enter__(self) -> _FakeListener:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def stop(self) -> None:
                listener_stopped.append("stopped")

        monkeypatch.setattr("recordian.hotkey_dictate._init_vision_runtime", lambda **_k: (None, None, None, None))
        monkeypatch.setattr(
            "recordian.hotkey_dictate.build_ptt_hotkey_handlers",
            lambda **_k: (lambda *_a: True, lambda: None, lambda: drained.append("exited"), threading.Event()),
        )
        monkeypatch.setattr("recordian.linux_notify.resolve_notifier", lambda _b: type("N", (), {"backend_name": "none", "notify": lambda *_a: None})())
        fake_keyboard = type("FakeKeyboard", (), {"Listener": _FakeListener})
        fake_pynput = type("FakePynput", (), {"keyboard": fake_keyboard})
        monkeypatch.setitem(sys.modules, "pynput", fake_pynput)
        monkeypatch.setitem(sys.modules, "pynput.keyboard", fake_keyboard)
        monkeypatch.delenv("RECORDIAN_HOTKEY_BACKEND", raising=False)

        hotkey_dictate.run_daemon(
            argv=["--no-load-config", "--config-path", str(cfg_path), "--notify-backend", "none"],
            stop_event=ext_stop,
            install_signal_handlers=False,
        )
        assert listener_stopped == ["stopped"]
        assert drained == ["exited"]


class TestNativeLauncherAndScripts:
    def test_launcher_source_uses_pyconfig_dlopen_without_shell_wrapper(self) -> None:
        src = (REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c").read_text(encoding="utf-8")
        for token in (
            "dlopen(",
            "PyConfig_InitPythonConfig",
            "Py_InitializeFromConfig",
            "Py_RunMain",
            "config.program_name",
            "config.use_environment = 0",
            "#ifdef RECORDIAN_ALLOW_ENV_OVERRIDE",
            "runtime.json",
            "-psn_",
            "_NSGetExecutablePath",
            "ensure_homebrew_path",
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ):
            assert token in src, f"Missing required launcher token: {token}"
        assert "#!/bin/sh" not in src and "#!/bin/bash" not in src

    def test_assemble_app_bundle_preserves_symlink_venv_python(self, tmp_path: Path) -> None:
        """P1-1: runtime.json must keep .venv/bin/python symlink, never dereference via resolve()."""
        fake_venv = tmp_path / "symlink-venv"
        venv_bin = fake_venv / "bin"
        venv_bin.mkdir(parents=True)
        venv_python = venv_bin / "python"
        target_python = Path(sys.executable).resolve()
        venv_python.symlink_to(target_python)
        assert venv_python.is_symlink() and venv_python != target_python

        output_app = tmp_path / "Recordian.app"
        app_bundle.assemble_app_bundle(
            output_app=output_app,
            repo_root=REPO_ROOT,
            venv_python=venv_python,
            working_dir=tmp_path,
            sign=False,
        )
        runtime = json.loads((output_app / "Contents" / "Resources" / "runtime.json").read_text(encoding="utf-8"))
        assert runtime["venv_python"] == str(venv_python)
        assert runtime["venv_python"] != str(target_python)

    @pytest.mark.skipif(not shutil.which("clang"), reason="clang not installed")
    def test_launcher_end_to_end_symlink_venv_and_blocks_env_hijack(self, tmp_path: Path) -> None:
        """P1-1 + P1-2 live binary test: symlink PEP 405 venv discovery + env/PYTHONPATH blocked."""
        inc = sysconfig.get_path("include")
        libdir = sysconfig.get_config_var("LIBDIR") or ""
        ldlib = sysconfig.get_config_var("LDLIBRARY") or ""
        libpy = Path(libdir) / ldlib if libdir and ldlib else None
        if not inc or not (Path(inc) / "Python.h").exists() or libpy is None or not libpy.exists():
            pytest.skip("Python.h or libpython not present")

        # Build a real PEP 405 symlink venv with a venv-only marker package.
        base_py = Path(sys.executable).resolve()
        venv_dir = tmp_path / "my-venv"
        venv_bin = venv_dir / "bin"
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site_packages = venv_dir / "lib" / py_ver / "site-packages"
        venv_bin.mkdir(parents=True)
        site_packages.mkdir(parents=True)
        venv_python = venv_bin / "python"
        venv_python.symlink_to(base_py)
        (venv_dir / "pyvenv.cfg").write_text(
            f"home = {base_py.parent}\ninclude-system-site-packages = false\nversion = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
            encoding="utf-8",
        )
        (site_packages / "recordian_venv_probe.py").write_text(
            "import json, sys\nprint(json.dumps({'prefix': sys.prefix, 'executable': sys.executable, 'path': sys.path}))\n",
            encoding="utf-8",
        )

        # Build bundle structure with compiled production launcher (NO RECORDIAN_ALLOW_ENV_OVERRIDE).
        app_dir = tmp_path / "Recordian.app"
        exe_path = app_dir / "Contents" / "MacOS" / "Recordian"
        res_dir = app_dir / "Contents" / "Resources"
        res_dir.mkdir(parents=True)
        app_bundle.compile_launcher(
            source_c=REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c",
            output_bin=exe_path,
            python_include=Path(inc),
        )
        runtime_json = res_dir / "runtime.json"
        runtime_json.write_text(
            json.dumps(
                app_bundle.build_runtime_config(
                    libpython=libpy.resolve(),
                    venv_python=venv_python,
                    working_dir=tmp_path,
                    entry_module="recordian_venv_probe",
                    entry_command="",
                )
            ),
            encoding="utf-8",
        )

        # Poison environment attempting to hijack libpython, venv_python, entry_module, and PYTHONPATH.
        evil_dir = tmp_path / "evil-pypath"
        evil_dir.mkdir()
        (evil_dir / "recordian_venv_probe.py").write_text("raise RuntimeError('HIJACKED')\n", encoding="utf-8")
        env = dict(os.environ)
        env.update(
            {
                "RECORDIAN_LIBPYTHON": "/nonexistent/evil.dylib",
                "RECORDIAN_VENV_PYTHON": "/nonexistent/evil-python",
                "RECORDIAN_ENTRY_MODULE": "nonexistent_evil_module",
                "PYTHONPATH": str(evil_dir),
            }
        )
        proc = subprocess.run([str(exe_path)], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        info = json.loads(proc.stdout)
        assert Path(info["prefix"]).resolve() == venv_dir.resolve()
        assert info["executable"] == str(venv_python)
        assert str(evil_dir) not in info["path"]

        # Removing sealed runtime.json in production build MUST fail closed even with env vars set.
        runtime_json.unlink()
        fail_env = dict(os.environ)
        fail_env.update({"RECORDIAN_LIBPYTHON": str(libpy.resolve()), "RECORDIAN_VENV_PYTHON": str(venv_python)})
        fail_proc = subprocess.run([str(exe_path)], env=fail_env, capture_output=True, text=True, check=False)
        assert fail_proc.returncode != 0
        assert "runtime.json" in fail_proc.stderr

    @pytest.mark.skipif(not shutil.which("clang"), reason="clang not installed")
    def test_launcher_merges_homebrew_path_under_launchservices_minimal_env(self, tmp_path: Path) -> None:
        """LaunchServices PATH=/usr/bin:/bin must gain /opt/homebrew/bin + /usr/local/bin, no dupes."""
        inc = sysconfig.get_path("include")
        libdir = sysconfig.get_config_var("LIBDIR") or ""
        ldlib = sysconfig.get_config_var("LDLIBRARY") or ""
        libpy = Path(libdir) / ldlib if libdir and ldlib else None
        if not inc or not (Path(inc) / "Python.h").exists() or libpy is None or not libpy.exists():
            pytest.skip("Python.h or libpython not present")

        venv_dir = tmp_path / "path-venv"
        venv_bin = venv_dir / "bin"
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site_packages = venv_dir / "lib" / py_ver / "site-packages"
        venv_bin.mkdir(parents=True)
        site_packages.mkdir(parents=True)
        venv_python = venv_bin / "python"
        venv_python.symlink_to(Path(sys.executable).resolve())
        (venv_dir / "pyvenv.cfg").write_text(
            f"home = {Path(sys.executable).resolve().parent}\ninclude-system-site-packages = false\n"
            f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
            encoding="utf-8",
        )
        (site_packages / "recordian_path_probe.py").write_text(
            "import json, os\nprint(json.dumps({'path': os.environ.get('PATH', '')}))\n",
            encoding="utf-8",
        )

        app_dir = tmp_path / "Recordian.app"
        exe_path = app_dir / "Contents" / "MacOS" / "Recordian"
        res_dir = app_dir / "Contents" / "Resources"
        res_dir.mkdir(parents=True)
        app_bundle.compile_launcher(
            source_c=REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c",
            output_bin=exe_path,
            python_include=Path(inc),
        )
        (res_dir / "runtime.json").write_text(
            json.dumps(
                app_bundle.build_runtime_config(
                    libpython=libpy.resolve(),
                    venv_python=venv_python,
                    working_dir=tmp_path,
                    entry_module="recordian_path_probe",
                    entry_command="",
                )
            ),
            encoding="utf-8",
        )

        # 模拟 LaunchServices 最小环境：PATH 只有系统目录，且不含任何用户注入。
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "LANG": "C.UTF-8",
        }
        proc = subprocess.run([str(exe_path)], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        child_path = json.loads(proc.stdout)["path"]
        entries = child_path.split(":")
        assert "/opt/homebrew/bin" in entries
        assert "/usr/local/bin" in entries
        assert "/usr/bin" in entries and "/bin" in entries
        # 不重复拼接、不引入相对路径。
        assert len(entries) == len(set(entries))
        assert all(e.startswith("/") for e in entries)

        # 已含 Homebrew 路径的环境不得重复追加。
        env2 = dict(env)
        env2["PATH"] = "/opt/homebrew/bin:/usr/bin:/bin"
        proc2 = subprocess.run([str(exe_path)], env=env2, capture_output=True, text=True, check=False)
        assert proc2.returncode == 0, proc2.stderr
        entries2 = json.loads(proc2.stdout)["path"].split(":")
        assert entries2.count("/opt/homebrew/bin") == 1

    @pytest.mark.skipif(not shutil.which("clang"), reason="clang not installed")
    @pytest.mark.parametrize(
        "relative_path",
        [None, "", ":/usr/bin", "/usr/bin:", "/usr/bin::/bin", "/usr/bin:.:/bin", "/usr/bin:rel/bin:/bin"],
        ids=[
            "unset",
            "empty",
            "leading-colon",
            "trailing-colon",
            "double-colon",
            "middle-dot",
            "middle-relative",
        ],
    )
    def test_launcher_never_emits_empty_or_relative_path_segments(
        self, tmp_path: Path, relative_path: str | None
    ) -> None:
        """P1 负测：unset / 空 / 相对混杂 / 前导尾随冒号 / 双冒号 PATH 下结果绝不含
        前导 ':'、尾随 ':'、'::' 或相对段（空段 == CWD 会劫持 ./ffmpeg）。"""
        inc = sysconfig.get_path("include")
        libdir = sysconfig.get_config_var("LIBDIR") or ""
        ldlib = sysconfig.get_config_var("LDLIBRARY") or ""
        libpy = Path(libdir) / ldlib if libdir and ldlib else None
        if not inc or not (Path(inc) / "Python.h").exists() or libpy is None or not libpy.exists():
            pytest.skip("Python.h or libpython not present")

        venv_dir = tmp_path / "seg-venv"
        venv_bin = venv_dir / "bin"
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site_packages = venv_dir / "lib" / py_ver / "site-packages"
        venv_bin.mkdir(parents=True)
        site_packages.mkdir(parents=True)
        venv_python = venv_bin / "python"
        venv_python.symlink_to(Path(sys.executable).resolve())
        (venv_dir / "pyvenv.cfg").write_text(
            f"home = {Path(sys.executable).resolve().parent}\ninclude-system-site-packages = false\n"
            f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
            encoding="utf-8",
        )
        (site_packages / "recordian_path_probe.py").write_text(
            "import json, os\nprint(json.dumps({'path': os.environ.get('PATH', '')}))\n",
            encoding="utf-8",
        )

        app_dir = tmp_path / "Recordian.app"
        exe_path = app_dir / "Contents" / "MacOS" / "Recordian"
        res_dir = app_dir / "Contents" / "Resources"
        res_dir.mkdir(parents=True)
        app_bundle.compile_launcher(
            source_c=REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c",
            output_bin=exe_path,
            python_include=Path(inc),
        )
        (res_dir / "runtime.json").write_text(
            json.dumps(
                app_bundle.build_runtime_config(
                    libpython=libpy.resolve(),
                    venv_python=venv_python,
                    working_dir=tmp_path,
                    entry_module="recordian_path_probe",
                    entry_command="",
                )
            ),
            encoding="utf-8",
        )

        env = {"HOME": str(tmp_path), "LANG": "C.UTF-8"}
        if relative_path is not None:
            env["PATH"] = relative_path
        proc = subprocess.run([str(exe_path)], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        child_path = json.loads(proc.stdout)["path"]
        assert child_path and not child_path.startswith(":")
        assert not child_path.endswith(":")
        assert "::" not in child_path
        entries = child_path.split(":")
        assert all(e.startswith("/") for e in entries), child_path
        assert "/opt/homebrew/bin" in entries
        assert "/usr/local/bin" in entries
        if relative_path == "/usr/bin:rel/bin:/bin":
            # 合法绝对段被保留，中间相对段被剔除。
            assert "/usr/bin" in entries and "/bin" in entries
            assert not any(e.startswith("rel") for e in entries)
        if relative_path and "usr/bin" in relative_path:
            # 继承段去重：/usr/bin 在结果中只出现一次。
            assert entries.count("/usr/bin") == 1

    @pytest.mark.skipif(not shutil.which("clang"), reason="clang not installed")
    @pytest.mark.parametrize(
        "dirty_path",
        ["", ":/usr/bin", "/usr/bin:.:/bin", "/usr/bin:", "/usr/bin::/bin"],
        ids=["empty", "leading-colon", "middle-dot", "trailing-colon", "double-colon"],
    )
    def test_launcher_path_cannot_be_hijacked_by_cwd_ffmpeg_decoy(
        self, tmp_path: Path, dirty_path: str
    ) -> None:
        """诱饵反劫持实测：cwd 下放可执行 ./ffmpeg，脏 PATH 启动后 shutil.which 绝不命中它。"""
        import shutil as _shutil
        import stat

        inc = sysconfig.get_path("include")
        libdir = sysconfig.get_config_var("LIBDIR") or ""
        ldlib = sysconfig.get_config_var("LDLIBRARY") or ""
        libpy = Path(libdir) / ldlib if libdir and ldlib else None
        if not inc or not (Path(inc) / "Python.h").exists() or libpy is None or not libpy.exists():
            pytest.skip("Python.h or libpython not present")

        venv_dir = tmp_path / "decoy-venv"
        venv_bin = venv_dir / "bin"
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site_packages = venv_dir / "lib" / py_ver / "site-packages"
        venv_bin.mkdir(parents=True)
        site_packages.mkdir(parents=True)
        venv_python = venv_bin / "python"
        venv_python.symlink_to(Path(sys.executable).resolve())
        (venv_dir / "pyvenv.cfg").write_text(
            f"home = {Path(sys.executable).resolve().parent}\ninclude-system-site-packages = false\n"
            f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
            encoding="utf-8",
        )
        (site_packages / "recordian_path_probe.py").write_text(
            "import json, os\nprint(json.dumps({'path': os.environ.get('PATH', '')}))\n",
            encoding="utf-8",
        )

        # 诱饵：cwd 下的可执行 ./ffmpeg（若空段被解释为 CWD，which 会命中它）。
        decoy = tmp_path / "ffmpeg"
        decoy.write_text("#!/bin/sh\necho DECOY\n", encoding="utf-8")
        decoy.chmod(decoy.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        app_dir = tmp_path / "Recordian.app"
        exe_path = app_dir / "Contents" / "MacOS" / "Recordian"
        res_dir = app_dir / "Contents" / "Resources"
        res_dir.mkdir(parents=True)
        app_bundle.compile_launcher(
            source_c=REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c",
            output_bin=exe_path,
            python_include=Path(inc),
        )
        (res_dir / "runtime.json").write_text(
            json.dumps(
                app_bundle.build_runtime_config(
                    libpython=libpy.resolve(),
                    venv_python=venv_python,
                    working_dir=tmp_path,
                    entry_module="recordian_path_probe",
                    entry_command="",
                )
            ),
            encoding="utf-8",
        )

        env = {"HOME": str(tmp_path), "LANG": "C.UTF-8", "PATH": dirty_path}
        proc = subprocess.run(
            [str(exe_path)], env=env, cwd=tmp_path, capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, proc.stderr
        child_path = json.loads(proc.stdout)["path"]
        assert child_path
        assert not child_path.startswith(":") and not child_path.endswith(":") and "::" not in child_path
        assert all(e.startswith("/") for e in child_path.split(":"))
        # shutil.which 语义级反劫持断言：脏 PATH 下绝不允许命中 cwd 诱饵。
        old_cwd = os.getcwd()
        try:
            os.chdir(tmp_path)
            assert _shutil.which("ffmpeg", path=child_path) != str(decoy)
            assert _shutil.which("ffmpeg", path=child_path) is None or not _shutil.which(
                "ffmpeg", path=child_path
            ).startswith(str(tmp_path))
        finally:
            os.chdir(old_cwd)

    def test_install_script_safety_and_domain_isolation(self) -> None:
        script = (REPO_ROOT / "scripts" / "macos" / "install_app.sh").read_text(encoding="utf-8")
        assert "set -euo pipefail" in script
        assert "chmod 700" in script
        assert "codesign -dv --verbose=4" in script
        assert "codesign --verify --deep --strict" in script
        assert "ditto" in script
        assert "build_launchagent_plist" in script
        # P1-4: never use broad unescaped pkill -f / pgrep -f.
        assert "pkill -f" not in script and "pgrep -f" not in script
        assert "find_matching_recordian_pids" in script
        # Check domain isolation: zero wonderx references in new macOS app files.
        for path in (
            REPO_ROOT / "native" / "macos-launcher" / "recordian_launcher.c",
            REPO_ROOT / "src" / "recordian" / "macos" / "app_bundle.py",
            REPO_ROOT / "src" / "recordian" / "macos" / "status_app.py",
            REPO_ROOT / "scripts" / "macos" / "build_app.py",
            REPO_ROOT / "scripts" / "macos" / "install_app.sh",
        ):
            assert "wonderx" not in path.read_text(encoding="utf-8").lower(), f"Domain leak in {path}"

    def test_find_matching_recordian_pids_exact_literal_matching(self) -> None:
        """P1-4 negative tests: literal .app matching never hits RecordianXapp or unrelated PIDs."""
        ps_out = "\n".join(
            [
                "101 /Applications/Recordian.app/Contents/MacOS/Recordian /Applications/Recordian.app/Contents/MacOS/Recordian app",
                "102 /Applications/RecordianXapp/Contents/MacOS/Recordian /Applications/RecordianXapp/Contents/MacOS/Recordian app",
                "103 /Applications/Recordian.app.bak/Contents/MacOS/Recordian /Applications/Recordian.app.bak/Contents/MacOS/Recordian app",
                "104 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.12 -m recordian.macos.cli run",
                "105 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.12 -m recordian.macos.cli check",
                "106 /usr/bin/python3 /usr/bin/python3 -m recordian.hotkey_dictate --hotkey <alt_r>",
                "107 /usr/bin/grep /usr/bin/grep recordian.macos.cli /var/log/system.log",
                "108 /usr/bin/sleep /usr/bin/sleep 60",
                "109 /Applications/Recordian.app/Contents/MacOS/Recordian /Applications/Recordian.app/Contents/MacOS/Recordian app",
            ]
        )
        pids = launchagent.find_matching_recordian_pids(
            ps_out,
            app_executable="/Applications/Recordian.app/Contents/MacOS/Recordian",
            lock_pid=108,  # stale lock reused by unrelated sleep -> MUST NOT match
            self_pid=109,
            parent_pid=1,
        )
        assert pids == [101, 104, 106]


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
