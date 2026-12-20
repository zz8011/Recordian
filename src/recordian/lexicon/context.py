"""Lightweight, non-blocking active desktop context detector for Tier-1 routing.

Probes the focused window title/class (Hyprland via ``hyprctl activewindow -j``)
with a short timeout and TTL cache so PTT presses never block. Fails silently to
an empty context in headless, CI, or non-Hyprland environments.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_DEFAULT_CACHE_TTL_S = 1.5
_DEFAULT_CMD_TIMEOUT_S = 0.08
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,31}|[\u4e00-\u9fff]{2,8}")
_GENERIC_SCOPE_SEGMENTS = frozenset({"org", "personal", "private", "public", "default", "root"})


@dataclass(frozen=True, slots=True)
class DesktopContext:
    """Snapshot of the currently focused desktop window."""

    app_class: str = ""
    window_title: str = ""

    @property
    def combined_lower(self) -> str:
        return f"{self.app_class} {self.window_title}".strip().lower()

    def tokens_lower(self) -> set[str]:
        if not self.app_class and not self.window_title:
            return set()
        return {m.group(0).lower() for m in _TOKEN_RE.finditer(f"{self.app_class} {self.window_title}")}


def probe_hyprland_window(*, timeout_s: float = _DEFAULT_CMD_TIMEOUT_S) -> DesktopContext:
    """Query active window from Hyprland if available; always fails closed to empty."""
    binary = shutil.which("hyprctl")
    if not binary:
        return DesktopContext()
    try:
        proc = subprocess.run(
            [binary, "activewindow", "-j"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except Exception:
        return DesktopContext()
    if proc.returncode != 0 or not proc.stdout.strip():
        return DesktopContext()
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return DesktopContext()
    if not isinstance(payload, dict):
        return DesktopContext()
    return DesktopContext(
        app_class=str(payload.get("class") or payload.get("initialClass") or "").strip(),
        window_title=str(payload.get("title") or payload.get("initialTitle") or "").strip(),
    )


class DesktopContextCache:
    """TTL-cached active window provider so repeated lookups cost <0.05 ms."""

    def __init__(
        self,
        *,
        ttl_s: float = _DEFAULT_CACHE_TTL_S,
        probe_fn: Any = None,
    ) -> None:
        self._ttl_s = max(0.0, float(ttl_s))
        if probe_fn is not None:
            self._probe_fn = probe_fn
        elif sys.platform == "darwin":
            # hyprctl does not exist here; use the permission-free window-server probe instead.
            from ..macos.context import probe_darwin_window

            self._probe_fn = probe_darwin_window
        else:
            self._probe_fn = probe_hyprland_window
        self._lock = threading.Lock()
        self._cached = DesktopContext()
        self._cached_at = 0.0

    def current(self) -> DesktopContext:
        now = time.monotonic()
        with self._lock:
            if self._cached_at > 0.0 and (now - self._cached_at) < self._ttl_s:
                return self._cached
        try:
            fresh = self._probe_fn()
            if not isinstance(fresh, DesktopContext):
                fresh = DesktopContext()
        except Exception:
            fresh = DesktopContext()
        with self._lock:
            self._cached = fresh
            self._cached_at = time.monotonic()
            return self._cached


def match_scope_hints(
    ctx: DesktopContext,
    *,
    rules: Sequence[dict[str, Any]] = (),
    known_scopes: Sequence[str] = (),
) -> set[str]:
    """Infer relevant scope prefixes from active window metadata.

    Supports both explicit user-configured regex ``rules`` (``{"pattern": ...,
    "scopes": [...]}``) and zero-config dynamic matching against segments of
    ``known_scopes`` from loaded snapshots (e.g. window title containing
    ``sinktalk`` boosts ``org/wonderx/sinktalk`` automatically).
    """
    combined = ctx.combined_lower
    if not combined:
        return set()
    matched: set[str] = set()
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        pat = str(rule.get("pattern") or "").strip()
        scopes = rule.get("scopes") or ()
        if not pat or not scopes:
            continue
        try:
            if re.search(pat, combined, re.IGNORECASE):
                for s in scopes:
                    s_clean = str(s).strip()
                    if s_clean:
                        matched.add(s_clean)
        except re.error:
            continue

    tokens = ctx.tokens_lower()
    for scope in known_scopes:
        s_clean = str(scope).strip()
        if not s_clean:
            continue
        segments = [seg.lower() for seg in s_clean.split("/") if seg]
        for seg in segments:
            if len(seg) < 3 or seg in _GENERIC_SCOPE_SEGMENTS:
                continue
            if seg in tokens or seg in combined:
                matched.add(s_clean)
                break
    return matched


def scope_match_strength(entry_scopes: Sequence[str], hints: set[str]) -> int:
    """Return 2 for exact/descendant scope match, 1 for ancestor scope match, 0 otherwise."""
    if not entry_scopes or not hints:
        return 0
    best = 0
    for es in entry_scopes:
        es_clean = es.rstrip("/")
        for h in hints:
            h_clean = h.rstrip("/")
            if es_clean == h_clean or es_clean.startswith(h_clean + "/"):
                return 2
            if h_clean.startswith(es_clean + "/"):
                best = max(best, 1)
    return best
