"""Tests for the two-tier dynamic lexicon, privacy gate, Tier-1 routing,
and Tier-2 near-homophone / typed contextual alias correction."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from recordian.auto_lexicon import AutoLexicon
from recordian.hotword_corrector import (
    ambiguous_pinyin_span,
    compose_effective_hotwords,
    correct_hotwords,
    resolve_tier2_lexicon,
)
from recordian.lexicon import (
    DesktopContext,
    DesktopContextCache,
    HeardAsRule,
    LexiconEntry,
    LexiconRegistry,
    Tier2Lexicon,
    TypedContextualAlias,
    add_blocklist_term,
    add_override_fix,
    add_override_term,
    endpoint_locality,
    filter_entries_for_endpoint,
    max_allowed_classification,
)
from recordian.lexicon.cli import main as lex_cli_main
from recordian.streaming_correction import StreamingHotwordCorrector


def _write_snapshot(path: Path, entries: list[dict], *, source: str = "test-src") -> None:
    payload = {
        "schema_version": 1,
        "source": source,
        "generated_at": "2026-12-03T12:00:00Z",
        "entries": entries,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Privacy gate tests (mechanical outbound filtering)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("", "local"),
        ("ws://127.0.0.1:8321/asr_stream_api_v1", "local"),
        ("http://localhost:8000/v1", "local"),
        ("http://[::1]:8321", "local"),
        ("http://192.168.5.111:42171/v1/systemone", "lan_or_tailnet"),
        ("http://10.0.0.5:8000", "lan_or_tailnet"),
        ("http://100.70.16.89:8321", "lan_or_tailnet"),
        ("https://node.tailnet.ts.net/v1", "lan_or_tailnet"),
        ("https://api.openai.com/v1/audio/transcriptions", "external"),
        ("wss://asr.cloud-vendor.example.com/ws", "external"),
        ("http://8.8.8.8:443", "external"),
        ("not a valid :: url", "external"),
    ],
)
def test_endpoint_locality_classification(endpoint: str, expected: str) -> None:
    assert endpoint_locality(endpoint) == expected


def test_privacy_gate_blocks_non_public_for_external_endpoints() -> None:
    entries = [
        LexiconEntry(term="OpenTool", classification="public"),
        LexiconEntry(term="InternalProj", classification="internal"),
        LexiconEntry(term="SecretNode", classification="confidential"),
        LexiconEntry(term="OwnerClient", classification="owner_only"),
    ]
    assert max_allowed_classification("confucius-asr", "ws://127.0.0.1:8321/asr_stream_api_v1") == "owner_only"
    assert max_allowed_classification("http-cloud", "https://api.vendor.com/v1") == "public"
    assert max_allowed_classification("qwen-asr", "") == "owner_only"

    ext = filter_entries_for_endpoint(entries, provider="http-cloud", endpoint="https://api.vendor.com/v1")
    assert [e.term for e in ext] == ["OpenTool"]

    lan = filter_entries_for_endpoint(entries, provider="jev", endpoint="http://192.168.5.111:42171/v1/systemone")
    assert len(lan) == 4

    capped = filter_entries_for_endpoint(
        entries,
        provider="confucius-asr",
        endpoint="ws://127.0.0.1:8321/asr_stream_api_v1",
        explicit_max_classification="internal",
    )
    assert [e.term for e in capped] == ["OpenTool", "InternalProj"]


# ---------------------------------------------------------------------------
# 2. Hot-reload, multi-source merging, precedence, and overrides
# ---------------------------------------------------------------------------


def test_registry_hot_reloads_and_preserves_last_good_on_corrupt_file(tmp_path: Path) -> None:
    lex_dir = tmp_path / "lexicons"
    ov_path = tmp_path / "overrides.json"
    snap_path = lex_dir / "01-org.json"
    _write_snapshot(
        snap_path,
        [{"term": "AlphaCore", "kind": "project", "scopes": ["org/acme"], "priority": 90}],
        source="org",
    )
    reg = LexiconRegistry(
        lexicon_dir=lex_dir,
        overrides_path=ov_path,
        context_cache=DesktopContextCache(probe_fn=lambda: DesktopContext()),
    )
    assert "AlphaCore" in reg.select_tier1_hotwords()

    # Update snapshot with a new mtime/size -> hot-reloaded without restart
    time.sleep(0.01)
    _write_snapshot(
        snap_path,
        [
            {"term": "AlphaCore", "kind": "project", "scopes": ["org/acme"], "priority": 90},
            {"term": "BetaEngine", "kind": "project", "scopes": ["org/acme"], "priority": 92},
        ],
        source="org",
    )
    hot = reg.select_tier1_hotwords()
    assert "BetaEngine" in hot
    assert "AlphaCore" in hot

    # Corrupt file -> registry keeps last-known-good snapshot instead of crashing or clearing
    time.sleep(0.01)
    snap_path.write_text("{not-valid-json", encoding="utf-8")
    hot_after_corrupt = reg.select_tier1_hotwords()
    assert "BetaEngine" in hot_after_corrupt


def test_registry_precedence_blocklist_and_overrides_survive_sync(tmp_path: Path) -> None:
    lex_dir = tmp_path / "lexicons"
    ov_path = tmp_path / "overrides.json"
    _write_snapshot(
        lex_dir / "org.json",
        [
            {"term": "NoisyCode", "kind": "term", "priority": 95},
            {"term": "OrbitTool", "kind": "tool", "priority": 80, "classification": "confidential"},
        ],
    )
    add_blocklist_term(ov_path, "NoisyCode")
    add_override_term(ov_path, term="UserTerm", kind="term", priority=99)
    add_override_fix(ov_path, src="o r b i", dst="OrbitTool", mode="exact")

    assert stat.S_IMODE(os.stat(ov_path).st_mode) == 0o600

    reg = LexiconRegistry(
        lexicon_dir=lex_dir,
        overrides_path=ov_path,
        context_cache=DesktopContextCache(probe_fn=lambda: DesktopContext()),
    )
    hot = reg.select_tier1_hotwords(provider="confucius-asr", endpoint="ws://127.0.0.1:8321/asr_stream_api_v1")
    assert "NoisyCode" not in hot
    assert "UserTerm" in hot
    assert "OrbitTool" in hot

    # External cloud endpoint must drop confidential OrbitTool AND its exact replacement
    ext_bundle = reg.build_tier2_bundle(provider="http-cloud", endpoint="https://api.vendor.com/v1")
    assert "OrbitTool" not in ext_bundle.terms
    assert ("o r b i", "OrbitTool") not in ext_bundle.exact_replacements


# ---------------------------------------------------------------------------
# 3. Context-aware Tier-1 routing & session recency feedback
# ---------------------------------------------------------------------------


def test_tier1_context_routing_and_correction_promotion(tmp_path: Path) -> None:
    lex_dir = tmp_path / "lexicons"
    _write_snapshot(
        lex_dir / "org.json",
        [
            {"term": f"GenericTerm{i}", "kind": "term", "scopes": ["org/acme"], "priority": 85}
            for i in range(10)
        ]
        + [
            {"term": "OrionRender", "kind": "project", "scopes": ["org/acme/orion"], "priority": 75},
            {"term": "VegaAudio", "kind": "project", "scopes": ["org/acme/vega"], "priority": 75},
        ],
    )

    active_ctx = DesktopContext(app_class="Ghostty", window_title="nvim ~/projects/orion/main.py")
    reg = LexiconRegistry(
        lexicon_dir=lex_dir,
        overrides_path=tmp_path / "ov.json",
        context_cache=DesktopContextCache(probe_fn=lambda: active_ctx),
        tier1_max_hotwords=5,
    )
    hot = reg.select_tier1_hotwords()
    # OrionRender (75 + 30 window scope boost = 105) beats GenericTerm* (85) into top-5!
    assert hot[0] == "OrionRender"
    assert "VegaAudio" not in hot

    # After Tier-2 corrects VegaAudio, feedback promotes it into Tier-1 for the next turn!
    reg.record_correction("VegaAudio")
    hot_next = reg.select_tier1_hotwords()
    assert "VegaAudio" in hot_next


# ---------------------------------------------------------------------------
# 4. Tier-2 untruncated index, spaced-letter fix, near-pinyin & typed aliases
# ---------------------------------------------------------------------------


def test_case_insensitive_spaced_ascii_replacement_respects_guards() -> None:
    reps = [("o r c e", "Orca")]
    text, changes = correct_hotwords("通过O R C E做项目，别忘了o r c e", [], replacements=reps)
    assert text == "通过Orca做项目，别忘了Orca"
    assert len(changes) == 2

    # Protected inside backticks stays untouched
    quoted, q_changes = correct_hotwords("日志里写着 `o r c e` 字符串", [], replacements=reps)
    assert quoted == "日志里写着 `o r c e` 字符串"
    assert q_changes == []


def test_near_pinyin_recalls_3_to_6_char_terms_without_touching_2_char_terms() -> None:
    pytest.importorskip("pypinyin")
    # 3-char 1-syllable near homophone: 本理论 (ben li lun) -> 本体论 (ben ti lun)
    span = ambiguous_pinyin_span(
        "我在用工具做本理论的项目",
        ["本体论"],
        allow_near_pinyin=True,
        meanings={"本体论": "知识图谱项目"},
    )
    assert span is not None
    assert span["surface"] == "本理论"
    assert span["candidates"] == ["本体论"]
    assert span["meanings"] == {"本体论": "知识图谱项目"}

    # Exact homophone still works and ranks ahead of near-homophone
    span_exact = ambiguous_pinyin_span(
        "打开北明引擎看看",
        ["北冥引擎", "北民引擎"],
        allow_near_pinyin=True,
    )
    assert span_exact is not None
    assert span_exact["surface"] == "北明引擎"
    assert span_exact["candidates"][0] == "北冥引擎"

    # Legacy mode (allow_near_pinyin=False) does NOT trigger near-pinyin
    assert ambiguous_pinyin_span("我在做本理论的项目", ["本体论"], allow_near_pinyin=False) is None

    # 2-char words must NEVER fuzzy-match across different syllables (no false-positive flood)
    assert ambiguous_pinyin_span("今天吃米饭", ["北冥"], allow_near_pinyin=True) is None

    # Far 3-char word (2+ syllables differ) must NOT match
    assert ambiguous_pinyin_span("这是本地方案", ["本体论"], allow_near_pinyin=True) is None


def test_tier2_lifts_64_term_cap_and_judges_typed_contextual_alias(tmp_path: Path) -> None:
    pytest.importorskip("pypinyin")
    # Build fake Jev CLI that accepts typed alias replace & near-pinyin pick with high confidence
    fake_jev = tmp_path / "fake_jev.py"
    fake_jev.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "answers = {}\n"
        "for qid in req['questions']:\n"
        "    if qid == 'alias':\n"
        "        answers[qid] = {'choice': 'replace', 'probabilities': {'keep': 0.05, 'replace': 0.95}}\n"
        "    elif qid == 'pick':\n"
        "        answers[qid] = {'choice': 'c0', 'probabilities': {'keep': 0.04, 'c0': 0.96}}\n"
        "print(json.dumps({'answers': answers}))\n",
        encoding="utf-8",
    )

    # 150 terms in Tier2Lexicon, placing 本体论 at position #149 (well beyond legacy 64 cap)
    filler = tuple(f"Term{i:03d}" for i in range(148))
    entries = {
        "本体论": LexiconEntry(term="本体论", kind="term", meaning="运营知识图谱项目"),
        "Recordian": LexiconEntry(
            term="Recordian",
            kind="tool",
            meaning="自研Linux语音听写软件",
            heard_as=(HeardAsRule(heard="recording", mode="contextual"),),
        ),
    }
    tier2 = Tier2Lexicon(
        terms=filler + ("本体论", "Recordian"),
        exact_replacements=(("o r c e", "Orca"),),
        contextual_aliases=(
            TypedContextualAlias(
                heard="recording",
                word="Recordian",
                kind="tool",
                meaning="自研Linux语音听写软件",
            ),
        ),
        entries_by_term=entries,
    )
    promoted: list[str] = []
    corrector = StreamingHotwordCorrector(
        [],
        enabled=True,
        timeout_s=2.0,
        provider="jev",
        jev_argv=[sys.executable, str(fake_jev)],
        tier2_lexicon=tier2,
        on_correction=promoted.append,
    )
    try:
        out = corrector.finish("通过o r c e做本理论的项目，recording现在很好用")
    finally:
        corrector.close()

    assert "Orca" in out
    assert "本体论" in out
    assert "Recordian" in out
    assert "Orca" in promoted
    assert "本体论" in promoted
    assert "Recordian" in promoted


def test_typed_alias_respects_weak_distribution_and_guards(tmp_path: Path) -> None:
    fake_jev = tmp_path / "weak_jev.py"
    fake_jev.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "answers = {qid: {'choice': 'replace', 'probabilities': {'keep': 0.40, 'replace': 0.60}} for qid in req['questions']}\n"
        "print(json.dumps({'answers': answers}))\n",
        encoding="utf-8",
    )
    tier2 = Tier2Lexicon(
        terms=("Recordian",),
        exact_replacements=(),
        contextual_aliases=(TypedContextualAlias(heard="recording", word="Recordian", kind="tool", meaning="语音软件"),),
        entries_by_term={},
    )
    corrector = StreamingHotwordCorrector(
        [],
        enabled=True,
        timeout_s=2.0,
        provider="jev",
        jev_argv=[sys.executable, str(fake_jev)],
        tier2_lexicon=tier2,
    )
    try:
        # Weak 0.60/0.40 must keep original text (0.70/0.20 conservative gate)
        assert corrector.finish("check the recording file") == "check the recording file"
        # Negation & quotes stay untouched too
        assert corrector.finish("不要打开recording") == "不要打开recording"
        assert corrector.finish("他说了“recording”这个词") == "他说了“recording”这个词"
    finally:
        corrector.close()


# ---------------------------------------------------------------------------
# 5. End-to-end args wiring + CLI smoke test
# ---------------------------------------------------------------------------


def test_args_wiring_and_lex_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lex_dir = tmp_path / "lexicons"
    ov_path = tmp_path / "overrides.json"
    _write_snapshot(
        lex_dir / "ontology.json",
        [{"term": "NebulaGraph", "kind": "project", "scopes": ["org/acme"], "priority": 90}],
    )

    assert lex_cli_main(["--lexicon-dir", str(lex_dir), "--overrides", str(ov_path), "add", "StarEngine", "--kind", "project"]) == 0
    assert lex_cli_main(["--lexicon-dir", str(lex_dir), "--overrides", str(ov_path), "fix", "o r c e→Orca"]) == 0
    capsys.readouterr()  # flush prior CLI lines
    assert lex_cli_main(["--lexicon-dir", str(lex_dir), "--overrides", str(ov_path), "status", "--json"]) == 0
    status_json = json.loads(capsys.readouterr().out)
    assert status_json["tier2_terms"] >= 3
    assert status_json["override_replacements"] == 1

    args = SimpleNamespace(
        hotword=[],
        asr_context="",
        hotword_replacement=[],
        contextual_aliases=[],
        asr_provider="confucius-asr",
        asr_realtime_endpoint="ws://127.0.0.1:8321/asr_stream_api_v1",
        correction_provider="jev",
        semif_endpoint="",
        enable_semif_correction=False,
        enable_particle_correction=False,
        enable_external_lexicons=True,
        lexicon_dir=str(lex_dir),
        lexicon_overrides=str(ov_path),
        lexicon_tier1_max=24,
        lexicon_max_classification="",
        lexicon_context_rules=[],
    )
    hot = compose_effective_hotwords(args)
    assert "NebulaGraph" in hot
    assert "StarEngine" in hot
    tier2 = resolve_tier2_lexicon(args)
    assert tier2 is not None
    assert ("o r c e", "Orca") in tier2.exact_replacements

    # Clean-auto removes newly added spoken fragments from auto_lexicon.db
    db_path = tmp_path / "auto.db"
    al = AutoLexicon(db_path=db_path)
    try:
        al._conn.execute("INSERT INTO lexicon_terms(term, seen_count, accept_count) VALUES('看一', 50, 50)")
        al._conn.execute("INSERT INTO lexicon_terms(term, seen_count, accept_count) VALUES('比如说', 50, 50)")
        al._conn.execute("INSERT INTO lexicon_terms(term, seen_count, accept_count) VALUES('NebulaGraph', 5, 5)")
        al._conn.commit()
    finally:
        al.close()
    assert lex_cli_main(["--lexicon-dir", str(lex_dir), "--overrides", str(ov_path), "clean-auto", "--db", str(db_path)]) == 0
    al2 = AutoLexicon(db_path=db_path)
    try:
        assert al2.term_info("看一") is None
        assert al2.term_info("比如说") is None
        assert al2.term_info("NebulaGraph") is not None
    finally:
        al2.close()


def test_legacy_asr_context_does_not_starve_snapshots_or_duplicate_prompt(tmp_path: Path) -> None:
    from recordian.linux_dictate import _resolve_asr_context

    lex_dir = tmp_path / "lexicons"
    _write_snapshot(
        lex_dir / "org.json",
        [
            {"term": "ActiveProject", "kind": "project", "scopes": ["org/acme"], "priority": 96},
            {"term": "ActiveTool", "kind": "tool", "scopes": ["org/acme"], "priority": 95},
        ],
    )
    stale_manual = [f"StaleWord{i:02d}" for i in range(24)]
    reg = LexiconRegistry(
        lexicon_dir=lex_dir,
        overrides_path=tmp_path / "ov.json",
        context_cache=DesktopContextCache(probe_fn=lambda: DesktopContext()),
        tier1_max_hotwords=10,
    )
    hot = reg.select_tier1_hotwords(manual_hotwords=stale_manual)
    assert "ActiveProject" in hot[:3]
    assert "ActiveTool" in hot[:3]

    # Pure lexicon-list lines in asr_context are stripped to avoid duplicating Tier-1 hotwords,
    # while prose sentences remain intact.
    args = SimpleNamespace(
        asr_context="这是一个研发讨论场景。\nStaleWord00, StaleWord01, ActiveTool",
        asr_context_preset="",
        enable_external_lexicons=True,
        lexicon_dir=str(lex_dir),
        lexicon_overrides=str(tmp_path / "ov.json"),
        lexicon_tier1_max=24,
        lexicon_context_rules=[],
        _lexicon_registry=reg,
    )
    resolved_ctx = _resolve_asr_context(args)
    assert "这是一个研发讨论场景。" in resolved_ctx
    assert "StaleWord00" not in resolved_ctx

