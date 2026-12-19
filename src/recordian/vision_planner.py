"""Privacy-tiered VLM planning loop for read-only mentoring and gated desktop control.

Mechanical privacy contract (reuses ``recordian.lexicon.privacy`` & ``schema``):
- ``confidential`` / ``owner_only`` (and any unknown classification — fail closed)
  are mechanically locked to the local/LAN private tier. Even when
  ``prefer_fast=True`` or the private endpoint is busy/unreachable/returns
  ``gpu_heavy``, requests NEVER spill over to the cloud/fast tier.
- ``public`` / ``internal`` may optionally route to ``fast`` or auto-fallback
  to ``fast`` when the private tier reports overload.
- Private VLM HTTP calls bypass environment proxy variables (``HTTP_PROXY`` /
  ``HTTPS_PROXY`` / ``ALL_PROXY``) via ``ProxyHandler({})``.
- Every VLM request payload enforces ``chat_template_kwargs: {"enable_thinking": false}``.
"""

from __future__ import annotations

import base64
import inspect
import ipaddress
import json
import logging
import math
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from .agent_feedback import should_require_local_tts
from .agent_response_overlay import AnnotationItem, AnnotationOverlayState
from .deskflow_active_screen import CoordinateMapper, ScreenCapture
from .desktop_control import (
    DesktopActionResult,
    EmergencyStopGuard,
    HyprlandDesktopController,
    default_cursorpos_fn,
)
from .jev_judge import request_jev_choices
from .lexicon.privacy import endpoint_locality
from .lexicon.schema import CLASSIFICATION_RANK, classification_rank

logger = logging.getLogger(__name__)

DEFAULT_PRIVATE_VLM_ENDPOINT = "http://127.0.0.1:8080/v1/chat/completions"
DEFAULT_PRIVATE_VLM_MODEL = "local-vlm"
DEFAULT_FAST_VLM_ENDPOINT = ""
DEFAULT_FAST_VLM_MODEL = "fast-vlm"

MAX_VLM_RESPONSE_BYTES = 4 * 1024 * 1024

_PRIVATE_LOCKED_RANK = CLASSIFICATION_RANK["confidential"]
_ALLOWED_LOCAL_LOCALITIES = frozenset({"local", "lan_or_tailnet"})
_VALID_MODES = frozenset({"mentor", "act"})
_VALID_BUTTONS = frozenset({"left", "right", "middle"})
_RISK_LEVELS = frozenset({"safe", "confirm", "deny"})
_HIGH_RISK_VERBS = frozenset(
    {
        "delete",
        "remove",
        "rm",
        "shutdown",
        "reboot",
        "format",
        "kill",
        "sudo",
        "payment",
        "send",
        "删除",
        "清空",
        "卸载",
        "格式化",
        "关机",
        "重启",
        "转账",
        "付款",
        "支付",
        "扣款",
        "发送",
        "发布",
        "授权",
        "提权",
        "终止",
        "强杀",
    }
)
_INVALID = object()

_SYSTEM_PROMPT_MENTOR = (
    "You are a concise Chinese desktop visual mentor. Look at the screenshot and answer in strict JSON: "
    '{"speech": "<concise Chinese explanation>", "annotations": '
    '[{"kind": "box|arrow|badge", "x": 0.0-1.0, "y": 0.0-1.0, "width": 0.0-1.0, "height": 0.0-1.0, '
    '"x2": 0.0-1.0, "y2": 0.0-1.0, "label": "...", "step": 1}]}. '
    "Do NOT output mouse/keyboard actions."
)

_SYSTEM_PROMPT_ACT = (
    "You are a desktop action planner. Output strict JSON: "
    '{"speech": "<concise Chinese summary>", "done": false, "annotations": [...], '
    '"actions": [{"type": "click|move|scroll|type|focus_last|done", '
    '"x": 0.0-1.0, "y": 0.0-1.0, "ref": "", "button": "left", "dy": 0, "dx": 0, "text": "", '
    '"risk": "safe|confirm|deny", "reason": "..."}]}.'
)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _normalize_endpoint(url: str) -> tuple[str, str, int | None, str]:
    """Normalize HTTP(S) endpoint URL to ``(scheme, host, port, path)`` for identity comparison."""
    raw = str(url or "").strip()
    if not raw:
        return ("", "", None, "")
    candidate = raw if "://" in raw else f"http://{raw}"
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return ("", raw.lower(), None, "")
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "").strip().lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        host = "__loopback__"
    else:
        try:
            ip = ipaddress.ip_address(host)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if ip.is_loopback:
                host = "__loopback__"
            else:
                host = str(ip)
        except ValueError:
            pass
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    path = (parsed.path or "").rstrip("/")
    return (scheme, host, port, path)


class PrivacyBlockedError(RuntimeError):
    """Raised when a privacy-locked request cannot complete locally and cloud fallback is forbidden."""

    def __init__(self, message: str, *, classification: str, cause: str = "") -> None:
        super().__init__(message)
        self.classification = classification
        self.cause = cause
        self.privacy_locked = True
        self.fallback_blocked = True


@dataclass(frozen=True, slots=True)
class VisionRouterConfig:
    """Externalizable configuration for dual-tier VLM routing."""

    private_endpoint: str = DEFAULT_PRIVATE_VLM_ENDPOINT
    private_model: str = DEFAULT_PRIVATE_VLM_MODEL
    fast_endpoint: str = DEFAULT_FAST_VLM_ENDPOINT
    fast_model: str = DEFAULT_FAST_VLM_MODEL
    prefer_fast: bool = False
    allow_fast_fallback: bool = True
    allow_private_loopback_proxy: bool = False
    trusted_private_endpoints: tuple[str, ...] = ()
    timeout_s: float = 30.0
    max_tokens: int = 512
    temperature: float = 0.1
    mode: str = "mentor"
    max_steps: int = 8
    max_consecutive_failures: int = 2

    def __post_init__(self) -> None:
        if self.mode not in _VALID_MODES:
            raise ValueError(f"unsupported planner mode: {self.mode!r} (expected 'mentor' or 'act')")
        if self.max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        if self.timeout_s <= 0 or not math.isfinite(self.timeout_s):
            raise ValueError("timeout_s must be positive and finite")

    @classmethod
    def from_env(cls, **overrides: Any) -> VisionRouterConfig:
        """Build configuration from ``RECORDIAN_VISION_*`` environment variables."""
        raw_trusted = os.environ.get("RECORDIAN_VISION_TRUSTED_PRIVATE_ENDPOINTS", "")
        trusted = tuple(part.strip() for part in raw_trusted.split(",") if part.strip())
        defaults: dict[str, Any] = {
            "private_endpoint": os.environ.get("RECORDIAN_VISION_PRIVATE_ENDPOINT", DEFAULT_PRIVATE_VLM_ENDPOINT).strip(),
            "private_model": os.environ.get("RECORDIAN_VISION_PRIVATE_MODEL", DEFAULT_PRIVATE_VLM_MODEL).strip()
            or DEFAULT_PRIVATE_VLM_MODEL,
            "fast_endpoint": os.environ.get("RECORDIAN_VISION_FAST_ENDPOINT", DEFAULT_FAST_VLM_ENDPOINT).strip(),
            "fast_model": os.environ.get("RECORDIAN_VISION_FAST_MODEL", DEFAULT_FAST_VLM_MODEL).strip()
            or DEFAULT_FAST_VLM_MODEL,
            "prefer_fast": _env_bool("RECORDIAN_VISION_PREFER_FAST", False),
            "allow_fast_fallback": _env_bool("RECORDIAN_VISION_ALLOW_FAST_FALLBACK", True),
            "allow_private_loopback_proxy": _env_bool("RECORDIAN_VISION_ALLOW_PRIVATE_LOOPBACK_PROXY", False),
            "trusted_private_endpoints": trusted,
            "mode": os.environ.get("RECORDIAN_VISION_MODE", "mentor").strip().lower() or "mentor",
        }
        defaults.update(overrides)
        return cls(**defaults)


@dataclass(frozen=True, slots=True)
class VLMResponse:
    """Normalized response from one VLM inference call."""

    tier: str  # "private" | "fast"
    endpoint: str
    model: str
    content: str
    raw: dict[str, Any] = field(default_factory=dict)
    fallback_used: bool = False


@dataclass(frozen=True, slots=True)
class PlannedAction:
    """One structured desktop action proposed by the VLM planner."""

    action_type: str  # "click" | "move" | "scroll" | "type" | "focus_last" | "done"
    x: float | None = None
    y: float | None = None
    ref: str = ""
    button: str = "left"
    dy: float = 0.0
    dx: float = 0.0
    text: str = ""
    risk: str = "safe"
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PlannerStepResult:
    """Outcome of one mentor or gated-execution step."""

    step: int
    mode: str
    tier: str
    model: str
    speech: str
    annotations: tuple[AnnotationItem, ...]
    proposed_actions: tuple[PlannedAction, ...]
    executed_results: tuple[DesktopActionResult, ...]
    done: bool = False
    aborted: bool = False
    abort_reason: str = ""
    fallback_used: bool = False


def is_privacy_locked(classification: str | None) -> bool:
    """Return True if ``classification`` must never leave local/LAN tiers.

    Unknown or missing classifications fail closed to locked (``>= confidential``).
    """
    return classification_rank(classification) >= _PRIVATE_LOCKED_RANK


def build_vlm_payload(
    *,
    model: str,
    prompt: str,
    png_bytes: bytes,
    system_prompt: str = "",
    max_tokens: int = 512,
    temperature: float = 0.1,
) -> dict[str, Any]:
    """Build an OpenAI-compatible multimodal chat payload.

    Always sets ``chat_template_kwargs: {"enable_thinking": False}`` so reasoning
    models skip thinking traces and keep desktop guidance low-latency.
    """
    b64 = base64.b64encode(png_bytes).decode("ascii")
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": str(prompt)},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }
    )
    return {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": float(temperature),
        "chat_template_kwargs": {"enable_thinking": False},
    }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject 3xx redirects so private VLM payloads can never be bounced off-host."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        try:
            fp.close()
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"VLM HTTP redirect {code} blocked")


def _supports_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name
        for param in sig.parameters.values()
    )


def _default_http_post(endpoint: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    # Bypass HTTP_PROXY / HTTPS_PROXY / ALL_PROXY and block HTTP 3xx redirects so
    # privacy-locked payloads can never be hijacked or bounced to an external host.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw_bytes = resp.read(MAX_VLM_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_VLM_RESPONSE_BYTES:
                raise RuntimeError(f"VLM response exceeded {MAX_VLM_RESPONSE_BYTES} byte limit")
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise RuntimeError("VLM response payload is not a JSON object")
            return parsed
    except urllib.error.HTTPError as exc:
        body = exc.read(1024).decode("utf-8", errors="replace")
        raise RuntimeError(f"VLM HTTP {exc.code}: {body}") from exc


def _extract_message_content(raw: Mapping[str, Any]) -> str:
    choices = raw.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            msg = first.get("message")
            if isinstance(msg, Mapping):
                content = msg.get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    return "".join(str(part.get("text", "")) for part in content if isinstance(part, Mapping))
    return ""


def _parse_json_object(text: str) -> dict[str, Any]:
    stripped = str(text or "").strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if 0 <= start < end:
            try:
                obj = json.loads(stripped[start : end + 1])
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                pass
    return {"speech": stripped, "annotations": [], "actions": []}


def _parse_finite_float(value: Any) -> float | object:
    if isinstance(value, bool):
        return _INVALID
    try:
        result = float(value)
    except (TypeError, ValueError):
        return _INVALID
    return result if math.isfinite(result) else _INVALID


def parse_annotations(raw_items: Any) -> tuple[AnnotationItem, ...]:
    if not isinstance(raw_items, list):
        return ()
    parsed: list[AnnotationItem] = []
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or "box").strip().lower()
        if kind not in {"box", "arrow", "badge"}:
            continue
        x = _parse_finite_float(item.get("x", 0.0))
        y = _parse_finite_float(item.get("y", 0.0))
        width = _parse_finite_float(item.get("width", 0.0))
        height = _parse_finite_float(item.get("height", 0.0))
        x2_raw = item.get("x2")
        y2_raw = item.get("y2")
        x2 = None if x2_raw is None else _parse_finite_float(x2_raw)
        y2 = None if y2_raw is None else _parse_finite_float(y2_raw)
        if _INVALID in (x, y, width, height, x2, y2):
            continue
        assert isinstance(x, float) and isinstance(y, float)
        assert isinstance(width, float) and isinstance(height, float)
        assert x2 is None or isinstance(x2, float)
        assert y2 is None or isinstance(y2, float)
        step_val = item.get("step")
        step = (
            int(step_val)
            if isinstance(step_val, (int, float)) and not isinstance(step_val, bool) and math.isfinite(step_val)
            else (idx if kind == "badge" else None)
        )
        parsed.append(
            AnnotationItem(
                kind=kind,
                x=x,
                y=y,
                width=width,
                height=height,
                x2=x2,
                y2=y2,
                label=str(item.get("label") or "").strip(),
                step=step,
                color=str(item.get("color") or "#9be564"),
            )
        )
    return tuple(parsed)


def parse_actions(raw_items: Any) -> tuple[PlannedAction, ...]:
    if not isinstance(raw_items, list):
        return ()
    actions: list[PlannedAction] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        atype = str(item.get("type") or "").strip().lower()
        if atype not in {"click", "move", "scroll", "type", "focus_last", "done"}:
            continue
        risk = str(item.get("risk") or "safe").strip().lower()
        if risk not in _RISK_LEVELS:
            risk = "confirm"
        x_raw = item.get("x")
        y_raw = item.get("y")
        x = None if x_raw is None else _parse_finite_float(x_raw)
        y = None if y_raw is None else _parse_finite_float(y_raw)
        if x is _INVALID or y is _INVALID:
            continue
        dy_raw = item.get("dy")
        dx_raw = item.get("dx")
        dy = 0.0 if dy_raw is None or dy_raw == "" else _parse_finite_float(dy_raw)
        dx = 0.0 if dx_raw is None or dx_raw == "" else _parse_finite_float(dx_raw)
        if dy is _INVALID or dx is _INVALID:
            continue
        button = str(item.get("button") or "left").strip().lower()
        if button not in _VALID_BUTTONS:
            continue
        assert x is None or isinstance(x, float)
        assert y is None or isinstance(y, float)
        assert isinstance(dy, float) and isinstance(dx, float)
        actions.append(
            PlannedAction(
                action_type=atype,
                x=x,
                y=y,
                ref=str(item.get("ref") or "").strip(),
                button=button,
                dy=dy,
                dx=dx,
                text=str(item.get("text") or ""),
                risk=risk,
                reason=str(item.get("reason") or "").strip(),
            )
        )
    return tuple(actions)


def assess_action_safety(
    action: PlannedAction,
    *,
    jev_judge_fn: Callable[..., dict[str, str | None]] | None = None,
    confirm_fn: Callable[[PlannedAction], bool] | None = None,
    classification: str = "confidential",
    jev_endpoint: str | None = None,
) -> tuple[bool, str]:
    """Gate desktop actions before execution (fail-closed on judge uncertainty or unsafe locality).

    Returns ``(allowed, reason)``. Uses declarative risk, heuristic destructive
    keyword checks (English and Chinese), optional ``jev_judge`` adjudication
    (blocked from external endpoints when ``classification`` is privacy-locked),
    and explicit user confirmation callbacks.
    """
    if action.risk == "deny":
        return False, "denied_by_planner_risk"
    if action.action_type == "done":
        return True, "done"
    haystack = f"{action.text} {action.reason} {action.ref}".lower()
    needs_confirm = action.risk == "confirm" or any(verb in haystack for verb in _HIGH_RISK_VERBS)
    if jev_judge_fn is not None:
        locked = is_privacy_locked(classification)
        effective_endpoint = (
            os.environ.get("SEMIF_BASE_URL", "") if jev_endpoint is None else str(jev_endpoint)
        ).strip()
        if locked and (
            not effective_endpoint
            or endpoint_locality(effective_endpoint) not in _ALLOWED_LOCAL_LOCALITIES
        ):
            # Fail-closed: never send privacy-locked action context to an unconfigured
            # (potentially remote via plumb.json) or public judge endpoint.
            needs_confirm = True
        else:
            judge_args = (
                2.0,
                f"action={action.action_type} text={action.text} reason={action.reason}",
                {
                    "safety": {
                        "criteria": {
                            "safe": "Routine harmless UI navigation",
                            "confirm": "Modifies state or submits sensitive command; requires confirmation",
                            "deny": "Destructive or dangerous action",
                        }
                    }
                },
            )
            judge_kwargs: dict[str, Any] = {}
            if locked and _supports_kwarg(jev_judge_fn, "strip_proxy"):
                judge_kwargs["strip_proxy"] = True
            if jev_endpoint is not None and effective_endpoint and _supports_kwarg(jev_judge_fn, "endpoint"):
                judge_kwargs["endpoint"] = effective_endpoint
            try:
                decision = jev_judge_fn(*judge_args, **judge_kwargs)
            except Exception:  # noqa: BLE001
                decision = None
            verdict = decision.get("safety") if isinstance(decision, Mapping) else None
            if verdict == "deny":
                return False, "denied_by_jev_judge"
            if verdict != "safe":
                # Fail closed on None, {}, missing/unknown verdict, or judge error.
                needs_confirm = True
    if needs_confirm:
        if confirm_fn is None:
            return False, "confirmation_required"
        if not confirm_fn(action):
            return False, "user_rejected"
    return True, "approved"


class VisionRouter:
    """Thread-safe dual-tier VLM router enforcing mechanical privacy locks."""

    def __init__(
        self,
        config: VisionRouterConfig | None = None,
        *,
        post_fn: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._config = config or VisionRouterConfig()
        self._post = post_fn or _default_http_post

    @property
    def config(self) -> VisionRouterConfig:
        with self._lock:
            return self._config

    def update_config(self, **changes: Any) -> VisionRouterConfig:
        """Hot-switch router parameters atomically."""
        with self._lock:
            updated = replace(self._config, **changes)
            self._config = updated
            return updated

    def select_route_order(
        self,
        classification: str,
        *,
        _config: VisionRouterConfig | None = None,
    ) -> list[tuple[str, str, str]]:
        """Return ordered ``[(tier, endpoint, model), ...]`` respecting privacy lock."""
        cfg = self.config if _config is None else _config
        locked = is_privacy_locked(classification)
        priv_ep = str(cfg.private_endpoint or "").strip()
        fast_ep = str(cfg.fast_endpoint or "").strip()
        private_entry = ("private", priv_ep, cfg.private_model)
        fast_entry = ("fast", fast_ep, cfg.fast_model)

        if locked:
            if not priv_ep:
                raise PrivacyBlockedError(
                    f"private endpoint is empty for privacy-locked classification {classification!r}",
                    classification=classification,
                    cause="missing_private_endpoint",
                )
            locality = endpoint_locality(priv_ep)
            if locality not in _ALLOWED_LOCAL_LOCALITIES:
                raise PrivacyBlockedError(
                    f"private endpoint locality {locality!r} is not allowed for classification {classification!r}",
                    classification=classification,
                    cause="unsafe_private_endpoint",
                )
            norm_priv = _normalize_endpoint(priv_ep)
            if fast_ep:
                norm_fast = _normalize_endpoint(fast_ep)
                if norm_priv == norm_fast:
                    raise PrivacyBlockedError(
                        "private_endpoint must not match fast_endpoint for privacy-locked requests",
                        classification=classification,
                        cause="private_matches_fast_endpoint",
                    )
                if (
                    locality in _ALLOWED_LOCAL_LOCALITIES
                    and not cfg.allow_private_loopback_proxy
                    and norm_priv[1:3] == norm_fast[1:3]
                ):
                    cause = (
                        "private_shares_fast_loopback_proxy"
                        if locality == "local"
                        else "private_shares_fast_lan_proxy"
                    )
                    raise PrivacyBlockedError(
                        f"private_endpoint shares a {locality} gateway host:port with fast_endpoint "
                        "(set allow_private_loopback_proxy=True only for explicitly verified isolation)",
                        classification=classification,
                        cause=cause,
                    )
            if cfg.trusted_private_endpoints:
                trusted_norms = {_normalize_endpoint(ep) for ep in cfg.trusted_private_endpoints}
                if norm_priv not in trusted_norms:
                    raise PrivacyBlockedError(
                        "private_endpoint is not in trusted_private_endpoints allowlist",
                        classification=classification,
                        cause="private_endpoint_not_trusted",
                    )
            return [private_entry]

        routes: list[tuple[str, str, str]] = []
        if cfg.prefer_fast:
            if fast_ep:
                routes.append(fast_entry)
            if (cfg.allow_fast_fallback or not routes) and priv_ep:
                routes.append(private_entry)
            return routes
        if priv_ep:
            routes.append(private_entry)
        if cfg.allow_fast_fallback and fast_ep:
            routes.append(fast_entry)
        return routes

    def call(
        self,
        *,
        prompt: str,
        png_bytes: bytes,
        classification: str = "confidential",
        system_prompt: str = "",
    ) -> VLMResponse:
        # Take one atomic config snapshot per call to prevent torn reads under hot-switch.
        cfg = self.config
        locked = is_privacy_locked(classification)
        routes = self.select_route_order(classification, _config=cfg)
        errors: list[str] = []
        for idx, (tier, endpoint, model) in enumerate(routes):
            payload = build_vlm_payload(
                model=model,
                prompt=prompt,
                png_bytes=png_bytes,
                system_prompt=system_prompt,
                max_tokens=cfg.max_tokens,
                temperature=cfg.temperature,
            )
            try:
                raw = self._post(endpoint, payload, cfg.timeout_s)
                content = _extract_message_content(raw)
                return VLMResponse(
                    tier=tier,
                    endpoint=endpoint,
                    model=model,
                    content=content,
                    raw=dict(raw) if isinstance(raw, Mapping) else {},
                    fallback_used=idx > 0,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{tier}({endpoint}): {exc}")
                continue
        detail = "; ".join(errors) or "no_route_available"
        if locked:
            raise PrivacyBlockedError(
                f"privacy-locked VLM request ({classification}) failed on local tier; "
                f"cloud fallback is mechanically blocked: {detail}",
                classification=classification,
                cause=detail,
            )
        raise RuntimeError(f"all VLM routes failed for {classification}: {detail}")


class VisionPlanner:
    """Dual-mode visual mentor (read-only default) and gated execution loop."""

    def __init__(
        self,
        router: VisionRouter,
        *,
        overlay: AnnotationOverlayState | None = None,
        controller: HyprlandDesktopController | None = None,
        kill_switch: EmergencyStopGuard | None = None,
        confirm_fn: Callable[[PlannedAction], bool] | None = None,
        jev_judge_fn: Callable[..., dict[str, str | None]] | None = None,
        jev_endpoint: str | None = None,
        speak_fn: Callable[[str], Any] | None = None,
        stop_speech_fn: Callable[[str], Any] | None = None,
    ) -> None:
        self.router = router
        self.overlay = overlay or AnnotationOverlayState()
        if kill_switch is None:
            self.kill_switch = EmergencyStopGuard(on_abort=self._on_emergency_abort)
        else:
            self.kill_switch = kill_switch
            self.kill_switch.add_abort_callback(self._on_emergency_abort)
        self.controller = controller or HyprlandDesktopController(
            kill_switch=self.kill_switch,
            cursorpos_fn=default_cursorpos_fn,
        )
        self.confirm_fn = confirm_fn
        self.jev_judge_fn = jev_judge_fn
        self.jev_endpoint = jev_endpoint
        self.speak_fn = speak_fn
        self.stop_speech_fn = stop_speech_fn
        self._run_lock = threading.Lock()
        self._active_runs = 0

    @property
    def is_running(self) -> bool:
        with self._run_lock:
            return self._active_runs > 0

    def reset_emergency_stop(self) -> None:
        """Reset kill-switch state between completed rounds."""
        self.kill_switch.reset()

    def _begin_session(self, *, reset_kill_switch: bool) -> None:
        with self._run_lock:
            if reset_kill_switch and self._active_runs == 0:
                self.kill_switch.reset()
            self._active_runs += 1

    def _end_session(self) -> None:
        with self._run_lock:
            self._active_runs = max(0, self._active_runs - 1)

    def _on_emergency_abort(self, reason: str) -> None:
        self.overlay.emergency_clear()
        if self.stop_speech_fn is not None:
            self.stop_speech_fn(reason)

    def _speak_for_classification(self, text: str, classification: str) -> None:
        if not text or self.speak_fn is None:
            return
        require_local = should_require_local_tts(classification)
        if _supports_kwarg(self.speak_fn, "require_local"):
            self.speak_fn(text, require_local=require_local)  # type: ignore[call-arg]
            return
        self.speak_fn(text)

    def _check_controller_takeover(self) -> None:
        checker = getattr(self.controller, "check_cursor_takeover", None)
        if callable(checker):
            checker()

    def _aborted_step(self, step: int, mode: str) -> PlannerStepResult:
        return PlannerStepResult(
            step=step,
            mode=mode,
            tier="none",
            model="",
            speech="",
            annotations=(),
            proposed_actions=(),
            executed_results=(),
            aborted=True,
            abort_reason=self.kill_switch.reason,
        )

    def run_mentor(
        self,
        *,
        prompt: str,
        capture_fn: Callable[[], ScreenCapture],
        classification: str = "confidential",
        reset_kill_switch: bool = True,
    ) -> PlannerStepResult:
        """Read-only mentor mode: capture -> annotate -> speak, never writes input.

        Cursor displacement takeover is intentionally disabled in mentor mode so
        users can freely move their pointer while reading visual annotations.
        """
        self._begin_session(reset_kill_switch=reset_kill_switch)
        try:
            if self.kill_switch.is_triggered:
                return self._aborted_step(1, "mentor")
            capture = capture_fn()
            if self.kill_switch.is_triggered:
                return self._aborted_step(1, "mentor")
            resp = self.router.call(
                prompt=prompt,
                png_bytes=capture.png_bytes,
                classification=classification,
                system_prompt=_SYSTEM_PROMPT_MENTOR,
            )
            if self.kill_switch.is_triggered:
                return self._aborted_step(1, "mentor")
            parsed = _parse_json_object(resp.content)
            speech = str(parsed.get("speech") or "").strip()
            annotations = parse_annotations(parsed.get("annotations"))
            if annotations:
                self.overlay.set_annotations(annotations, monitor_name=capture.monitor.name)
            else:
                self.overlay.clear(reason="empty_annotations")
            if speech and self.speak_fn is not None:
                self._speak_for_classification(speech, classification)
            return PlannerStepResult(
                step=1,
                mode="mentor",
                tier=resp.tier,
                model=resp.model,
                speech=speech,
                annotations=annotations,
                proposed_actions=(),
                executed_results=(),
                done=True,
                fallback_used=resp.fallback_used,
            )
        finally:
            self._end_session()

    def run_execution_loop(
        self,
        *,
        prompt: str,
        capture_fn: Callable[[], ScreenCapture],
        classification: str = "confidential",
        max_steps: int | None = None,
        use_default_jev: bool = False,
        reset_kill_switch: bool = True,
    ) -> list[PlannerStepResult]:
        """Gated execution loop with confirmation gate, step cap, circuit breaker, and kill-switch."""
        self._begin_session(reset_kill_switch=reset_kill_switch)
        try:
            cfg = self.router.config
            limit = cfg.max_steps if max_steps is None else max(1, int(max_steps))
            jev_fn = self.jev_judge_fn or (request_jev_choices if use_default_jev else None)
            history: list[PlannerStepResult] = []
            step_feedback: list[str] = []
            consecutive_failures = 0

            for step in range(1, limit + 1):
                self._check_controller_takeover()
                if self.kill_switch.is_triggered:
                    history.append(self._aborted_step(step, "act"))
                    break
                capture = capture_fn()
                mapper = CoordinateMapper(capture.monitor, image_size=capture.image_size)
                step_prompt = f"{prompt}\nStep {step}/{limit}."
                if step_feedback:
                    step_prompt += "\nPrevious steps:\n" + "\n".join(step_feedback[-4:])
                resp = self.router.call(
                    prompt=step_prompt,
                    png_bytes=capture.png_bytes,
                    classification=classification,
                    system_prompt=_SYSTEM_PROMPT_ACT,
                )
                self._check_controller_takeover()
                if self.kill_switch.is_triggered:
                    history.append(self._aborted_step(step, "act"))
                    break
                parsed = _parse_json_object(resp.content)
                speech = str(parsed.get("speech") or "").strip()
                annotations = parse_annotations(parsed.get("annotations"))
                actions = parse_actions(parsed.get("actions"))
                done = bool(parsed.get("done", False))
                if annotations:
                    self.overlay.set_annotations(annotations, monitor_name=capture.monitor.name)
                else:
                    self.overlay.clear(reason="empty_annotations")
                if speech and self.speak_fn is not None:
                    self._speak_for_classification(speech, classification)

                results: list[DesktopActionResult] = []
                aborted = False
                abort_reason = ""
                for action in actions:
                    self._check_controller_takeover()
                    if self.kill_switch.is_triggered:
                        aborted = True
                        abort_reason = self.kill_switch.reason
                        break
                    if action.action_type == "done":
                        done = True
                        break
                    allowed, reason = assess_action_safety(
                        action,
                        jev_judge_fn=jev_fn,
                        confirm_fn=self.confirm_fn,
                        classification=classification,
                        jev_endpoint=self.jev_endpoint,
                    )
                    if not allowed:
                        results.append(
                            DesktopActionResult(
                                ok=False,
                                backend="safety_gate",
                                action=action.action_type,
                                error=reason,
                            )
                        )
                        aborted = True
                        abort_reason = reason
                        break
                    exec_res = self._execute_action(action, mapper)
                    results.append(exec_res)
                    if not exec_res.ok:
                        consecutive_failures += 1
                        if self.kill_switch.is_triggered:
                            aborted = True
                            abort_reason = self.kill_switch.reason
                            break
                        if consecutive_failures >= cfg.max_consecutive_failures:
                            aborted = True
                            abort_reason = f"circuit_breaker:{consecutive_failures}"
                            break
                    else:
                        consecutive_failures = 0

                if results:
                    summary = "; ".join(
                        f"{r.action}:{'ok' if r.ok else f'err({r.error})'}" for r in results
                    )
                    step_feedback.append(f"Step {step}: {summary}")
                elif speech:
                    step_feedback.append(f"Step {step}: no actions ({speech[:80]})")

                step_result = PlannerStepResult(
                    step=step,
                    mode="act",
                    tier=resp.tier,
                    model=resp.model,
                    speech=speech,
                    annotations=annotations,
                    proposed_actions=actions,
                    executed_results=tuple(results),
                    done=done,
                    aborted=aborted,
                    abort_reason=abort_reason,
                    fallback_used=resp.fallback_used,
                )
                history.append(step_result)
                if done or aborted:
                    break
            return history
        finally:
            self._end_session()

    def _execute_action(self, action: PlannedAction, mapper: CoordinateMapper) -> DesktopActionResult:
        if action.action_type == "move":
            if action.x is None or action.y is None:
                return DesktopActionResult(
                    ok=False, backend="planner", action="move", error="missing_coordinates"
                )
            gx, gy = mapper.norm_to_global_logical(action.x, action.y)
            return self.controller.move_cursor(gx, gy)
        if action.action_type == "click":
            if action.x is not None and action.y is not None:
                gx, gy = mapper.norm_to_global_logical(action.x, action.y)
                return self.controller.click(gx, gy, button=action.button, ref=action.ref)
            return self.controller.click(button=action.button, ref=action.ref)
        if action.action_type == "scroll":
            return self.controller.scroll(action.dy, action.dx)
        if action.action_type == "type":
            return self.controller.type_text(action.text)
        if action.action_type == "focus_last":
            return self.controller.focus_last()
        return DesktopActionResult(ok=False, backend="planner", action=action.action_type, error="unsupported_action")


def build_vision_runtime(
    *,
    router_config: VisionRouterConfig | None = None,
    tts_player: Any | None = None,
    kill_switch: EmergencyStopGuard | None = None,
    overlay: AnnotationOverlayState | None = None,
    text_committer: Any | None = None,
) -> tuple[EmergencyStopGuard, AnnotationOverlayState, Any | None, VisionPlanner]:
    """Assemble the live Recordian vision-mentor + TTS barge-in runtime bundle."""
    from .agent_feedback import speak_agent_text, stop_agent_speech
    from .audio_feedback import HttpTTSPlayer, TTSConfig

    guard = kill_switch or EmergencyStopGuard()
    overlay_state = overlay or AnnotationOverlayState()
    player = tts_player
    if player is None:
        try:
            player = HttpTTSPlayer(TTSConfig.from_env())
        except Exception as exc:  # noqa: BLE001
            logger.warning("TTS runtime disabled due to config/init error: %s", exc)
            player = None

    resolved_router_cfg = router_config
    if resolved_router_cfg is None:
        try:
            resolved_router_cfg = VisionRouterConfig.from_env()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Invalid RECORDIAN_VISION_* env config, falling back to safe defaults: %s", exc)
            resolved_router_cfg = VisionRouterConfig()

    router = VisionRouter(resolved_router_cfg)
    controller = HyprlandDesktopController(
        kill_switch=guard,
        text_committer=text_committer,
        cursorpos_fn=default_cursorpos_fn,
    )

    def _speak_via_player(text: str, *, require_local: bool = True) -> Any:
        if player is None:
            return None
        if require_local and endpoint_locality(player.config.endpoint) not in _ALLOWED_LOCAL_LOCALITIES:
            return None
        return speak_agent_text(text, player, require_local=require_local)

    planner = VisionPlanner(
        router,
        overlay=overlay_state,
        controller=controller,
        kill_switch=guard,
        speak_fn=_speak_via_player if player is not None else None,
        stop_speech_fn=(lambda reason: stop_agent_speech(player, reason=reason)) if player is not None else None,
    )
    return guard, overlay_state, player, planner


def run_once_with_overlay_guard(
    planner: VisionPlanner,
    *,
    prompt: str,
    classification: str = "confidential",
    locked_output: str | None = None,
    mode: str | None = None,
    capture_kwargs: Mapping[str, Any] | None = None,
) -> PlannerStepResult | list[PlannerStepResult]:
    """Convenience entrypoint wiring ``capture_active_screen`` + ``overlay.capture_guard``."""
    from .deskflow_active_screen import capture_active_screen

    extra = dict(capture_kwargs or {})

    def _capture() -> ScreenCapture:
        return capture_active_screen(
            locked_output=locked_output,
            overlay_guard=planner.overlay.capture_guard(),
            **extra,
        )

    effective_mode = mode or planner.router.config.mode
    if effective_mode == "act":
        return planner.run_execution_loop(prompt=prompt, capture_fn=_capture, classification=classification)
    return planner.run_mentor(prompt=prompt, capture_fn=_capture, classification=classification)
