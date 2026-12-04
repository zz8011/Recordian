"""Compatibility helpers and settings entrypoint forwarding to native_settings."""

from __future__ import annotations

from typing import Any

from recordian.runtime_config import normalize_runtime_config
from recordian.tray_utils import (
    build_gtk_hotkey_spec,
    format_hotkey_spec,
    normalize_hotkey_token,
    parse_bool,
)

HOTKEY_CAPTURE_FIELDS = {"hotkey", "stop_hotkey", "toggle_hotkey"}


def coerce_bool(value: object, *, default: bool) -> bool:
    """Coerce a value to bool."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return parse_bool(value, default=default)
    return default


def load_hotkey_default_config(*, include_sound_defaults: bool) -> dict[str, Any]:
    """Load the default hotkey config from the hotkey parser."""
    from recordian.hotkey_dictate import build_parser as build_hotkey_parser

    parser = build_hotkey_parser()
    defaults = vars(parser.parse_args([]))
    return normalize_runtime_config(
        defaults,
        include_sound_defaults=include_sound_defaults,
        allow_auto_fallback_commit=False,
    )


def open_settings_gtk(app: Any, *, current: dict[str, Any], page: str = "preferences", **legacy: Any) -> Any:
    """Forward settings window creation to :func:`recordian.native_settings.open_settings_gtk`."""
    from recordian.native_settings import open_settings_gtk as _open_native_settings

    return _open_native_settings(app, current=current, page=page, **legacy)


__all__ = [
    "HOTKEY_CAPTURE_FIELDS",
    "coerce_bool",
    "parse_bool",
    "normalize_hotkey_token",
    "format_hotkey_spec",
    "build_gtk_hotkey_spec",
    "load_hotkey_default_config",
    "open_settings_gtk",
]
