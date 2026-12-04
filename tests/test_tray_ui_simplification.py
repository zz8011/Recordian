"""Behavior tests for the simplified tray menu and settings form.

GTK cases build real widgets against a temporary config. They must not
construct TrayApp or BackendManager: that manager's cleanup can stop the
live hotkey process.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from recordian.recommended_profile import (
    CONFUCIUS_LOCAL_WS_ENDPOINT,
    CREDENTIAL_KEYS,
    LANGUAGE_CHOICES,
    PROVIDER_CHOICES,
    RECOMMENDED_PROFILE_NOTICE,
    TRIGGER_MODE_CHOICES,
    choice_id,
    choice_label,
    confucius_endpoint_problem,
    http_cloud_endpoint_problem,
    merge_recommended_profile,
    migrate_confucius_realtime_endpoint,
    recommended_profile_values,
    status_headline,
)
from recordian.tray_app import RecentRunObservation, UiState

SECRET = "kept-credential"
REFINE_SECRET = "kept-refine-credential"


def test_recommended_profile_preserves_secrets_hotwords_and_unknown_fields() -> None:
    current = {
        "asr_api_key": SECRET,
        "refine_api_key": REFINE_SECRET,
        "remote_paste_key": "kept-remote",
        "remote_code": "kept-remote-code",
        "asr_context": "微信, Recordian",
        "hotword": ["自定义热词"],
        "hotword_replacement": ["错词→正词"],
        "semif_endpoint": "http://10.2.2.2:9/semif",
        "input_device": "headset",
        "custom_unknown_flag": {"keep": True},
        "asr_realtime_endpoint": "http://127.0.0.1:8000",
        "auto_hard_enter": True,
        "enable_text_refine": True,
        "enable_streaming_refine": True,
        "enable_semif_correction": True,
        "correction_provider": "jev",
        "jev_timeout_s": 1.5,
        "contextual_aliases": [{"heard": "jeff", "word": "jev", "meaning": "软件工具"}],
    }
    merged = merge_recommended_profile(current)
    profile = recommended_profile_values()

    assert CREDENTIAL_KEYS.isdisjoint(profile)
    assert merged["asr_api_key"] == SECRET
    assert merged["refine_api_key"] == REFINE_SECRET
    assert merged["remote_paste_key"] == "kept-remote"
    assert merged["remote_code"] == "kept-remote-code"
    assert merged["asr_context"] == "微信, Recordian"
    assert merged["hotword"] == ["自定义热词"]
    assert merged["hotword_replacement"] == ["错词→正词"]
    assert merged["semif_endpoint"] == "http://10.2.2.2:9/semif"
    assert merged["input_device"] == "headset"
    assert merged["custom_unknown_flag"] == {"keep": True}
    assert merged["asr_provider"] == "confucius-asr"
    assert merged["asr_realtime_endpoint"] == CONFUCIUS_LOCAL_WS_ENDPOINT
    assert merged["qwen_language"] == "auto"
    assert merged["enable_streaming_commit"] is True
    assert merged["auto_hard_enter"] is False
    assert merged["enable_text_refine"] is False
    assert merged["enable_voice_wake"] is False
    assert merged["enable_remote_paste"] is False
    # A user's configured SemIf and contextual aliases survive the profile;
    # the profile itself stays silent so fresh generic defaults remain off.
    assert "enable_semif_correction" not in profile
    assert merged["enable_semif_correction"] is True
    assert merged["contextual_aliases"] == [{"heard": "jeff", "word": "jev", "meaning": "软件工具"}]
    assert "correction_provider" not in profile
    assert "jev_timeout_s" not in profile
    assert merged["correction_provider"] == "jev"
    assert merged["jev_timeout_s"] == 1.5
    assert "enable_semif_correction" not in merge_recommended_profile({})
    assert merge_recommended_profile({}).get("enable_semif_correction", False) is False
    assert merged["trigger_mode"] == "ptt"
    assert merged["hotkey"] == "<ctrl_r>"
    assert merged["toggle_hotkey"] == "<alt_r>"
    assert merged["sample_rate"] == 16000
    assert merged["channels"] == 1
    assert merged["record_format"] == "wav"
    assert merged["record_backend"] == "auto"
    assert merged["commit_backend"] == "fcitx"
    assert merged["enable_streaming_refine"] is False
    assert current["custom_unknown_flag"] == {"keep": True}
    assert "口令" in RECOMMENDED_PROFILE_NOTICE
    assert "还没保存" in RECOMMENDED_PROFILE_NOTICE
    assert "ws://" not in RECOMMENDED_PROFILE_NOTICE
    assert "http://" not in RECOMMENDED_PROFILE_NOTICE


@pytest.mark.parametrize("choices", [TRIGGER_MODE_CHOICES, LANGUAGE_CHOICES, PROVIDER_CHOICES])
def test_choice_ids_round_trip(choices: tuple[tuple[str, str], ...]) -> None:
    for item_id, _label in choices:
        assert choice_id(choices, choice_label(choices, item_id)) == item_id
    assert choice_id(choices, "legacy-custom") == "legacy-custom"
    assert choice_label(choices, "legacy-custom") == "legacy-custom"


@pytest.mark.parametrize(
    ("raw", "migrated"),
    [
        ("", CONFUCIUS_LOCAL_WS_ENDPOINT),
        ("http://127.0.0.1:8000", CONFUCIUS_LOCAL_WS_ENDPOINT),
        ("http://127.0.0.1:8000/", CONFUCIUS_LOCAL_WS_ENDPOINT),
        ("HTTP://127.0.0.1:8000/v1/realtime", CONFUCIUS_LOCAL_WS_ENDPOINT),
        ("http://127.0.0.1:8000/v1/audio/transcriptions", CONFUCIUS_LOCAL_WS_ENDPOINT),
    ],
)
def test_stock_stale_realtime_endpoint_migrates(raw: str, migrated: str) -> None:
    assert migrate_confucius_realtime_endpoint(raw) == migrated


@pytest.mark.parametrize(
    "raw",
    [
        "ws://10.1.2.3:9000/asr_stream_api_v1",
        "wss://speech.example/asr_stream_api_v1",
        "ws://127.0.0.1:8321",
        "http://10.9.8.7:9999/custom",
        "http://127.0.0.1:8001",
        "http://192.168.5.111:40002",
    ],
)
def test_custom_realtime_endpoints_are_not_rewritten(raw: str) -> None:
    assert migrate_confucius_realtime_endpoint(raw) is None


def test_confucius_endpoint_rules_accept_custom_paths_and_reject_bad_hosts() -> None:
    assert confucius_endpoint_problem("ws://10.1.2.3:9000/asr_stream_api_v1") is None
    assert confucius_endpoint_problem("wss://speech.example/proxy/stream?x=1") is None
    assert confucius_endpoint_problem("ws://127.0.0.1:8321") is None
    assert confucius_endpoint_problem("ws://[::1]:8321/custom") is None
    assert confucius_endpoint_problem("ws://127.0.0.1:8321/v1/realtime") is None
    custom = confucius_endpoint_problem("http://10.9.8.7:9999/custom")
    assert custom is not None
    assert "不会被自动改掉" in custom
    assert "10.9.8.7" not in custom
    bad_port = confucius_endpoint_problem("ws://127.0.0.1:99999/custom")
    assert bad_port is not None
    assert "端口" in bad_port
    bad_v6 = confucius_endpoint_problem("ws://[::1:8321/custom")
    assert bad_v6 is not None
    cloud = http_cloud_endpoint_problem("ws://127.0.0.1:8321/asr_stream_api_v1", "")
    assert cloud is not None
    assert http_cloud_endpoint_problem("http://192.168.5.111:40002", "https://example/v1/audio/transcriptions") is None
    missing_host = http_cloud_endpoint_problem("", "http://:80/v1")
    assert missing_host is not None
    assert "主机" in missing_host
    bad_http_port = http_cloud_endpoint_problem("http://192.168.5.111:70000", "")
    assert bad_http_port is not None
    assert "端口" in bad_http_port


def test_status_headline_uses_app_state_and_hotkey() -> None:
    ready = UiState(status="idle", backend_running=True, detail="Ready")
    assert status_headline(ready, {"trigger_mode": "ptt", "hotkey": "<ctrl_r>"}) == "就绪 · 按住 右 Ctrl 说话"
    assert status_headline(UiState(status="recording", backend_running=True)) == "正在听写"
    assert status_headline(UiState(status="processing", backend_running=True)) == "正在识别"
    assert status_headline(UiState(status="warming", backend_running=True)) == "正在准备"
    assert status_headline(UiState(status="error", backend_running=True, detail="boom")) == "出错"
    stopped = status_headline(
        UiState(status="stopped", backend_running=False),
        {"trigger_mode": "toggle", "hotkey": "<alt_r>"},
    )
    assert stopped == "已停止 · 按 右 Alt 开始或停止"
    observed = UiState(
        status="idle",
        backend_running=True,
        last_run=RecentRunObservation(text="你好", asr_path="prefetched", detected_language="zh"),
    )
    headline = status_headline(observed, {"trigger_mode": "ptt", "hotkey": "<ctrl_r>"})
    assert "你好" not in headline
    assert "prefetched" not in headline


def _gtk():
    gi = pytest.importorskip("gi")
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk

    checked = Gtk.init_check([])
    ready = checked[0] if isinstance(checked, tuple) else bool(checked)
    if not ready:
        pytest.skip("GTK display is not available")
    return Gtk, GLib


def _pump(glib: Any, rounds: int = 40) -> None:
    context = glib.MainContext.default()
    for _ in range(rounds):
        while context.pending():
            context.iteration(False)


def _menu_labels(menu: Any) -> list[str]:
    labels = []
    for child in menu.get_children():
        getter = getattr(child, "get_label", None)
        if getter is not None and getter():
            labels.append(getter())
    return labels


class _Root:
    def after(self, _delay: int, callback=None):
        if callback is not None:
            callback()
        return "after-id"


class _Backend:
    def __init__(self) -> None:
        self.restart_calls = 0
        self.start_calls = 0
        self.stop_calls = 0

    def restart(self) -> None:
        self.restart_calls += 1

    def start(self) -> None:
        self.start_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1


class _Indicator:
    def __init__(self) -> None:
        self.icon = ""

    def set_icon(self, path: str) -> None:
        self.icon = path


def _fake_app(tmp_path: Path, config: dict[str, Any]) -> Any:
    path = tmp_path / "hotkey.json"
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    app = type("FakeApp", (), {})()
    app.config_path = path
    app.state = UiState(status="idle", backend_running=True, detail="Ready")
    app.root = _Root()
    app.backend = _Backend()
    app.calls: list[Any] = []
    app._config = dict(config)
    app._get_cached_config = lambda: app._config
    app._invalidate_config_cache = lambda: None
    app._update_tray_menu = lambda: None
    app._gtk_settings_window = None
    app._menu_syncing = False
    app._menu_sync_depth = 0
    app._preset_menu_last_sync_ts = 0.0
    app._appindicator_png_cache = {}
    app.indicator = _Indicator()
    app.open_context_editor = lambda: app.calls.append("context")
    app.open_settings = lambda: app.calls.append("settings")
    app.copy_last_text = lambda: app.calls.append("copy")
    app.open_speaker_enrollment_wizard = lambda: app.calls.append("speaker")
    app.open_diagnostics = lambda: app.calls.append("diagnostics")
    app.quit = lambda: app.calls.append("quit")
    app.toggle_streaming_commit = lambda enabled: app.calls.append(("streaming", bool(enabled)))
    app.toggle_text_refine = lambda enabled: app.calls.append(("refine", bool(enabled)))
    app.toggle_voice_wake = lambda enabled: app.calls.append(("wake", bool(enabled)))
    app.switch_preset = lambda name: app.calls.append(("preset", name))
    return app


def test_menu_refresh_does_not_mutate_or_restart(tmp_path: Path) -> None:
    gtk, glib = _gtk()
    from recordian.tray_menu import build_appindicator_menu, update_tray_menu

    config = {
        "trigger_mode": "ptt",
        "hotkey": "<ctrl_r>",
        "enable_streaming_commit": False,
        "enable_text_refine": True,
        "enable_voice_wake": False,
        "refine_preset": "default",
    }
    app = _fake_app(tmp_path, config)
    app._gtk = gtk
    app._glib = glib
    menu = build_appindicator_menu(app, None, gtk, glib)
    labels = _menu_labels(menu)
    assert "开始听写" not in labels
    assert any(label == "暂停听写" for label in labels)
    assert "边说边出字" not in labels
    assert "常用词..." not in labels
    assert "设置..." in labels
    assert "复制上次文字" in labels
    assert "文字润色" in labels
    assert "语音唤醒" not in labels
    assert app._appindicator_status_item.get_label() == "就绪 · 按住 右 Ctrl 说话"

    assert "更多" not in labels
    assert "润色风格：默认" in labels
    assert "声纹注册..." not in labels
    assert "诊断..." not in labels
    assert app._appindicator_preset_menu_item.get_sensitive()

    app._config["enable_text_refine"] = False
    app._config["enable_streaming_commit"] = True
    app._config["enable_voice_wake"] = True
    stored = json.loads(app.config_path.read_text(encoding="utf-8"))
    stored.update(
        {
            "enable_text_refine": False,
            "enable_streaming_commit": True,
            "enable_voice_wake": True,
            "refine_preset": "formal",
        }
    )
    app.config_path.write_text(json.dumps(stored), encoding="utf-8")
    app._preset_menu_last_sync_ts = 0.0
    app.calls.clear()
    update_tray_menu(app)
    _pump(glib)
    assert app.calls == []
    assert app.backend.restart_calls == 0
    assert app._appindicator_streaming_item is None
    assert not app._appindicator_text_refine_item.get_active()
    assert app._appindicator_voice_wake_item is None
    assert not app._appindicator_preset_menu_item.get_sensitive()

    app._config["enable_text_refine"] = True
    stored["enable_text_refine"] = True
    app.config_path.write_text(json.dumps(stored), encoding="utf-8")
    app._preset_menu_last_sync_ts = 0.0
    app.calls.clear()
    update_tray_menu(app)
    _pump(glib)
    assert app.calls == []
    assert app.backend.restart_calls == 0
    assert app._appindicator_preset_items["formal"].get_active()

    intent = app._appindicator_preset_items["intent"]
    intent.set_active(True)
    assert ("preset", "intent") in app.calls


def test_preset_submenu_shows_active_label_and_rebuilds_on_switch(tmp_path: Path) -> None:
    gtk, glib = _gtk()
    from recordian.tray_menu import build_appindicator_menu, update_tray_menu

    config = {
        "trigger_mode": "ptt",
        "hotkey": "<ctrl_r>",
        "enable_text_refine": True,
        "refine_preset": "default",
    }
    app = _fake_app(tmp_path, config)
    app._gtk = gtk
    app._glib = glib
    menu = build_appindicator_menu(app, None, gtk, glib)

    assert "润色风格：默认" in _menu_labels(menu)
    assert app._appindicator_preset_menu_item.get_label() == "润色风格：默认"
    initial_items = dict(app._appindicator_preset_items)
    assert initial_items["default"].get_active() is True
    assert initial_items["formal"].get_active() is False

    # Switch to formal and sync: root label updates and submenu rebuilds with fresh widgets.
    app._config["refine_preset"] = "formal"
    stored = json.loads(app.config_path.read_text(encoding="utf-8"))
    stored["refine_preset"] = "formal"
    app.config_path.write_text(json.dumps(stored), encoding="utf-8")
    app._preset_menu_last_sync_ts = 0.0
    app.calls.clear()
    update_tray_menu(app)
    _pump(glib)

    assert app.calls == []
    assert app.backend.restart_calls == 0
    assert app._appindicator_preset_menu_item.get_label() == "润色风格：正式"
    formal_items = dict(app._appindicator_preset_items)
    assert formal_items["formal"] is not initial_items["formal"]
    assert formal_items["formal"].get_active() is True
    assert sum(1 for item in formal_items.values() if item.get_active()) == 1

    # Switch to English and sync again.
    app._config["refine_preset"] = "English"
    stored["refine_preset"] = "English"
    app.config_path.write_text(json.dumps(stored), encoding="utf-8")
    app._preset_menu_last_sync_ts = 0.0
    app.calls.clear()
    update_tray_menu(app)
    _pump(glib)

    assert app.calls == []
    assert app.backend.restart_calls == 0
    assert app._appindicator_preset_menu_item.get_label() == "润色风格：English"
    english_items = dict(app._appindicator_preset_items)
    assert english_items["English"] is not formal_items["English"]
    assert english_items["English"].get_active() is True
    assert sum(1 for item in english_items.values() if item.get_active()) == 1


def test_preset_menu_label_and_rebuild_without_gi(tmp_path: Path) -> None:
    from recordian.tray_menu import build_appindicator_menu, update_tray_menu

    class _FakeMenu:
        def __init__(self) -> None:
            self._children: list[Any] = []

        def append(self, item: Any) -> None:
            self._children.append(item)

        def remove(self, item: Any) -> None:
            if item in self._children:
                self._children.remove(item)

        def get_children(self) -> list[Any]:
            return list(self._children)

        def show_all(self) -> None:
            return None

    class _FakeMenuItem:
        def __init__(self, label: str = "") -> None:
            self._label = label
            self._sensitive = True
            self._submenu: Any = None
            self._handlers: dict[str, list[Any]] = {}

        def get_label(self) -> str:
            return self._label

        def set_label(self, label: str) -> None:
            self._label = label

        def get_sensitive(self) -> bool:
            return self._sensitive

        def set_sensitive(self, sensitive: bool) -> None:
            self._sensitive = bool(sensitive)

        def set_submenu(self, submenu: Any) -> None:
            self._submenu = submenu

        def connect(self, signal: str, callback: Any) -> None:
            self._handlers.setdefault(signal, []).append(callback)

        def _emit(self, signal: str) -> None:
            for cb in self._handlers.get(signal, []):
                cb(self)

    class _FakeSeparatorMenuItem(_FakeMenuItem):
        pass

    class _FakeCheckMenuItem(_FakeMenuItem):
        def __init__(self, label: str = "") -> None:
            super().__init__(label=label)
            self._active = False

        def get_active(self) -> bool:
            return self._active

        def set_active(self, active: bool) -> None:
            flag = bool(active)
            if self._active == flag:
                return
            self._active = flag
            self._emit("toggled")

    class _FakeRadioMenuItem(_FakeMenuItem):
        def __init__(self, group: _FakeRadioMenuItem | None = None, label: str = "") -> None:
            super().__init__(label=label)
            self._group: list[_FakeRadioMenuItem] = group._group if group is not None else []
            self._group.append(self)
            self._active = group is None

        def get_active(self) -> bool:
            return self._active

        def set_active(self, active: bool) -> None:
            flag = bool(active)
            if self._active == flag:
                return
            if flag:
                for sibling in list(self._group):
                    if sibling is not self and sibling._active:
                        sibling._active = False
                        sibling._emit("toggled")
            self._active = flag
            self._emit("toggled")

    class _FakeGtk:
        Menu = _FakeMenu
        MenuItem = _FakeMenuItem
        SeparatorMenuItem = _FakeSeparatorMenuItem
        CheckMenuItem = _FakeCheckMenuItem
        RadioMenuItem = _FakeRadioMenuItem

    class _FakeGLib:
        def __init__(self) -> None:
            self._queue: list[Any] = []

        def idle_add(self, fn: Any) -> int:
            self._queue.append(fn)
            return len(self._queue)

        def flush(self) -> None:
            while self._queue:
                fn = self._queue.pop(0)
                if fn():
                    self._queue.append(fn)

    glib = _FakeGLib()
    config = {
        "trigger_mode": "ptt",
        "hotkey": "<ctrl_r>",
        "enable_text_refine": True,
        "refine_preset": "default",
    }
    app = _fake_app(tmp_path, config)
    app._gtk = _FakeGtk
    app._glib = glib

    menu = build_appindicator_menu(app, None, _FakeGtk, glib)
    assert "润色风格：默认" in _menu_labels(menu)
    assert app._appindicator_preset_menu_item.get_label() == "润色风格：默认"
    assert app._appindicator_preset_menu_item.get_sensitive() is True
    initial_items = dict(app._appindicator_preset_items)
    assert initial_items["default"].get_active() is True
    assert sum(1 for item in initial_items.values() if item.get_active()) == 1

    # Switch config to formal: root label updates and submenu rebuilds with fresh widgets.
    app._config["refine_preset"] = "formal"
    stored = json.loads(app.config_path.read_text(encoding="utf-8"))
    stored["refine_preset"] = "formal"
    app.config_path.write_text(json.dumps(stored), encoding="utf-8")
    app._preset_menu_last_sync_ts = 0.0
    app.calls.clear()
    update_tray_menu(app)
    glib.flush()

    assert app.calls == []
    assert app.backend.restart_calls == 0
    assert app._appindicator_preset_menu_item.get_label() == "润色风格：正式"
    formal_items = dict(app._appindicator_preset_items)
    assert formal_items["formal"] is not initial_items["formal"]
    assert formal_items["formal"].get_active() is True
    assert sum(1 for item in formal_items.values() if item.get_active()) == 1

    # Switch to English: root label shows English and submenu rebuilds again.
    app._config["refine_preset"] = "English"
    stored["refine_preset"] = "English"
    app.config_path.write_text(json.dumps(stored), encoding="utf-8")
    app._preset_menu_last_sync_ts = 0.0
    app.calls.clear()
    update_tray_menu(app)
    glib.flush()

    assert app.calls == []
    assert app.backend.restart_calls == 0
    assert app._appindicator_preset_menu_item.get_label() == "润色风格：English"
    english_items = dict(app._appindicator_preset_items)
    assert english_items["English"] is not formal_items["English"]
    assert english_items["English"].get_active() is True
    assert sum(1 for item in english_items.values() if item.get_active()) == 1

    # Disable text refine: submenu sensitivity updates cleanly while keeping label.
    app._config["enable_text_refine"] = False
    stored["enable_text_refine"] = False
    app.config_path.write_text(json.dumps(stored), encoding="utf-8")
    app._preset_menu_last_sync_ts = 0.0
    app.calls.clear()
    update_tray_menu(app)
    glib.flush()

    assert app.calls == []
    assert app._appindicator_preset_menu_item.get_sensitive() is False
    assert app._appindicator_preset_menu_item.get_label() == "润色风格：English"
    disabled_items = dict(app._appindicator_preset_items)
    assert disabled_items["English"] is not english_items["English"]

    # Re-enable text refine and activate "intent": triggers switch_preset("intent").
    app._config["enable_text_refine"] = True
    stored["enable_text_refine"] = True
    app.config_path.write_text(json.dumps(stored), encoding="utf-8")
    app._preset_menu_last_sync_ts = 0.0
    app.calls.clear()
    update_tray_menu(app)
    glib.flush()

    assert app._appindicator_preset_menu_item.get_sensitive() is True
    app._appindicator_preset_items["intent"].set_active(True)
    assert ("preset", "intent") in app.calls
