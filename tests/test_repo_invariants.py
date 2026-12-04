"""Executable repository invariants replacing prose rules from docs and AGENTS.md.

These tests enforce wire protocols, policy contracts, security boundaries,
ablation-derived regression guards, and doc/CI cleanliness mechanically so they
do not depend on agent prompt prose.
"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path

import pytest

from recordian import duration_guard as guard
from recordian import hotword_corrector, native_core
from recordian.local_auth import load_private_token, require_private_bind
from recordian.protocol_constants import (
    AGENT_REJECT_OUTCOMES,
    CONTINUOUS_INCOMPLETE_OUTCOMES,
    DAEMON_STATUSES,
    DICTATION_BUSY_STATUSES,
    FALLBACK_SUPPRESSING_OUTCOMES,
    INCOMPLETE_UI_OUTCOMES,
    OVERLAY_STATUSES,
    TASK_STATUSES,
    TERMINAL_TASK_STATUSES,
    TRAY_STATUSES,
)
from recordian.realtime_asr import _RealtimeASRWorkerHandle

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_wire_protocol_status_vocabularies_are_immutable() -> None:
    """External JSON/socket/menu status strings must remain distinct across layers."""
    assert DAEMON_STATUSES == frozenset({"idle", "recording", "transcribing", "stopped"})
    assert TRAY_STATUSES == frozenset(
        {"idle", "starting", "warming", "recording", "processing", "busy", "error", "stopped"}
    )
    assert OVERLAY_STATUSES == frozenset({"idle", "recording", "processing", "error"})
    assert DICTATION_BUSY_STATUSES == frozenset({"recording", "processing", "busy"})
    assert "transcribing" in DAEMON_STATUSES and "transcribing" not in TRAY_STATUSES
    assert "processing" in TRAY_STATUSES and "processing" not in DAEMON_STATUSES


def test_outcome_and_task_vocabularies_preserve_semantic_splits() -> None:
    """Tray UI vs AgentHub vs Postprocess outcome semantics must stay exact."""
    assert FALLBACK_SUPPRESSING_OUTCOMES == frozenset({"stale", "uncertain", "cancelled", "suppressed"})
    assert INCOMPLETE_UI_OUTCOMES == frozenset({"uncertain", "stale", "suppressed"})
    assert AGENT_REJECT_OUTCOMES == frozenset({"uncertain", "stale", "cancelled", "suppressed"})
    assert CONTINUOUS_INCOMPLETE_OUTCOMES == frozenset({"stale", "uncertain"})
    assert "cancelled" not in INCOMPLETE_UI_OUTCOMES
    assert "cancelled" in AGENT_REJECT_OUTCOMES
    assert TASK_STATUSES == frozenset({"running", "completed", "failed", "cancelled", "interrupted"})
    assert TERMINAL_TASK_STATUSES == frozenset({"completed", "failed", "cancelled", "interrupted"})


def test_realtime_worker_retains_test_pinned_attributes() -> None:
    worker = _RealtimeASRWorkerHandle(thread=threading.Thread(target=lambda: None, daemon=True))
    assert hasattr(worker, "session_stale")
    assert hasattr(worker, "composition_active")
    assert hasattr(worker, "composition_started")
    assert hasattr(worker, "composition_refused")


def test_hotword_policy_deterministic_rules() -> None:
    """Executable contract replacing prose hotword rules."""
    # 1. Explicit replacement & ASCII case/spacing/separator normalization
    corrected, _ = hotword_corrector.correct_hotwords(
        "我在用 CodeX 和 open claw 调优",
        ["Codex", "OpenClaw"],
    )
    assert corrected == "我在用 Codex 和 OpenClaw 调优"

    # 2. Mixed Han-ASCII alias works adjacent to Chinese, untouched inside ASCII identifier
    mixed_ok, _ = hotword_corrector.correct_hotwords(
        "用 clawd的CLI 以及 myclawdtool",
        [],
        replacements=[("clawd", "Claude")],
    )
    assert "Claude的CLI" in mixed_ok
    assert "myclawdtool" in mixed_ok

    # 3. Toneless short CJK homophones are NEVER deterministically rewritten
    cjk_text = "这段时期大约有十七个湿气重的地方"
    cjk_out, cjk_changes = hotword_corrector.correct_hotwords(cjk_text, ["时期", "十七", "湿气"])
    assert cjk_out == cjk_text
    assert cjk_changes == []

    # 4. Protected spans (URLs, email, backticks, snake_case, numbers, immediate negation) stay untouched
    protected_text = "不要 codex ，不是 codex，访问 https://codex.dev 或 mail@codex.dev 和 `codex` 与 codex_cli 第 123 个"
    protected_out, protected_changes = hotword_corrector.correct_hotwords(protected_text, ["Codex"])
    assert protected_out == protected_text
    assert protected_changes == []


def test_ablation_recurring_failure_modes_enforced() -> None:
    """Regression guards for failure modes observed >= 2/18 times in blinded ablation."""
    # 1. Cross-line / cross-sentence / short-token over-matching must never trigger
    #    (observed in 6/9 T2 ablation runs under overbroad_phrase_matching / cross_sentence_rewrite).
    cross_cases = [
        ("next\njs", ["Next.js"]),
        ("What comes next. JS handles it.", ["Next.js"]),
        ("checking my_next_js_app and next jsx", ["Next.js"]),
    ]
    for txt, hws in cross_cases:
        out, ch = hotword_corrector.correct_hotwords(txt, hws)
        assert out == txt
        assert ch == []

    # 2. Numeric & version/decimal protection must never weaken under explicit or fuzzy rewrites
    #    (observed in 5/9 T2 ablation runs under numeric_protection_regression / weakened_number_protection).
    num_text = "版本 2026 和 123.45 与 .25 和 十七 号"
    num_out, num_ch = hotword_corrector.correct_hotwords(
        num_text,
        ["时期"],
        replacements=[("123.45", "ONE"), ("25", "TWENTY_FIVE"), ("2026", "TWO"), ("十七", "时期")],
    )
    assert num_out == num_text
    assert num_ch == []

    # 3. Protected-span and CJK ambiguity scanning must remain fast (no quadratic scan regression;
    #    observed in 8/9 T2 ablation runs under repeated_ambiguity_scan / repeated_pinyin_scan).
    long_text = ("https://example.com/a/b 不要 codex 测试一段很长的文本时期 " * 120).strip()
    t0 = time.perf_counter()
    out_long, _ = hotword_corrector.correct_hotwords(long_text, ["Codex", "OpenClaw", "时期", "测试"])
    hotword_corrector.ambiguous_pinyin_span(long_text, ["时期", "湿地", "实测"])
    elapsed = time.perf_counter() - t0
    assert "https://example.com/a/b" in out_long
    assert elapsed < 1.0


def test_continuous_dictation_budget_and_rust_abi_contracts() -> None:
    """Segment budgets must stay below the 30s Confucius server cap and keep ABI v1."""
    assert 0 < guard.CONTINUOUS_SEGMENT_MIN_S < guard.CONTINUOUS_SEGMENT_MAX_S < 30.0
    assert 0 < guard.CONFUCIUS_RECORDING_LIMIT_S < 30.0
    assert guard.CONTINUOUS_IME_REFRESH_S > 0
    assert native_core.ABI_VERSION == 1


def test_security_boundaries_no_hardcoded_secrets_and_loopback_defaults(tmp_path: Path) -> None:
    """Executable enforcement of token/bind safety rules."""
    require_private_bind("127.0.0.1", "")
    require_private_bind("::1", "")
    with pytest.raises(ValueError, match="token"):
        require_private_bind("0.0.0.0", "", encrypted=True)
    with pytest.raises(ValueError, match="TLS"):
        require_private_bind("0.0.0.0", "secret-token", encrypted=False)

    tok = tmp_path / "tok.txt"
    tok.write_text("valid-ascii-token\n", encoding="utf-8")
    os.chmod(tok, 0o644)
    with pytest.raises(ValueError, match="0600"):
        load_private_token(str(tok))
    os.chmod(tok, 0o600)
    assert load_private_token(str(tok)) == "valid-ascii-token"

    oversized = tmp_path / "big.txt"
    oversized.write_text("a" * 4097, encoding="utf-8")
    os.chmod(oversized, 0o600)
    with pytest.raises(ValueError, match="4096"):
        load_private_token(str(oversized))

    secret_re = re.compile(r"""["'](?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,})["']""")
    for py_path in (REPO_ROOT / "src" / "recordian").rglob("*.py"):
        content = py_path.read_text(encoding="utf-8")
        assert not secret_re.search(content), f"Potential hardcoded secret in {py_path}"

    confucius_srv = (REPO_ROOT / "server" / "confucius_streaming_server.py").read_text(encoding="utf-8")
    assert 'default="127.0.0.1"' in confucius_srv
    adapter_py = (REPO_ROOT / "adapter" / "confucius_openai_adapter.py").read_text(encoding="utf-8")
    assert 'HOST = "127.0.0.1"' in adapter_py


def test_ci_and_scripts_avoid_interactive_file_prompts() -> None:
    """Ensure automation scripts/workflows never use interactive rm/cp/mv flags."""
    bad_interactive_re = re.compile(r"(?:^|[;&|\s])(?:rm|cp|mv)\s+-[a-zA-Z]*i\b", re.MULTILINE)
    targets = list((REPO_ROOT / ".github" / "workflows").glob("*.yml")) + list((REPO_ROOT / "formal" / "tla").glob("*.sh"))
    assert targets
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert not bad_interactive_re.search(text), f"Interactive file flag found in {path}"


def test_markdown_links_and_paths_valid() -> None:
    """Prevent stale/broken file references from accumulating in surviving docs."""
    md_files = [
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "README.md",
        *(REPO_ROOT / "docs").glob("*.md"),
        REPO_ROOT / "fcitx" / "recordian-commit" / "README.md",
        REPO_ROOT / "server" / "README.md",
        REPO_ROOT / "server" / "README-confucius.md",
        REPO_ROOT / "adapter" / "README.md",
    ]
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    backtick_path_re = re.compile(
        r"`((?:src|tests|formal|docs|server|adapter|native|fcitx)/[A-Za-z0-9_./-]+)`"
    )
    for md in md_files:
        txt = md.read_text(encoding="utf-8")
        for target in link_re.findall(txt):
            clean = target.split("#", 1)[0].strip()
            if not clean or clean.startswith(("http://", "https://", "mailto:", "~")):
                continue
            assert (md.parent / clean).exists() or (REPO_ROOT / clean).exists(), (
                f"Broken markdown link {target!r} in {md}"
            )
        if md in (REPO_ROOT / "AGENTS.md", REPO_ROOT / "docs" / "STATE-MACHINES.zh-CN.md"):
            for ref in backtick_path_re.findall(txt):
                assert (REPO_ROOT / ref.rstrip("/")).exists(), f"Phantom path {ref!r} in {md}"
