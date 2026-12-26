import pytest

from recordian.hotword_corrector import correct_hotwords


def test_ascii_case_and_spacing_variants_use_canonical_form() -> None:
    text = "回去开 CodeX 或者用 open claw 来开发"
    corrected, changes = correct_hotwords(text, ["OPENCLAW", "OpenClaw", "open claw", "Codex"])
    assert "Codex" in corrected
    assert "OpenClaw" in corrected
    assert "CodeX" not in corrected
    assert "open claw" not in corrected
    assert ("CodeX", "Codex") in changes
    assert ("open claw", "OpenClaw") in changes


def test_ascii_edit_distance_one_corrects_near_miss() -> None:
    corrected, changes = correct_hotwords("把代码提交到 Githup 上", ["github"])
    assert corrected == "把代码提交到 github 上"
    assert changes == [("Githup", "github")]


def test_ascii_edit_distance_never_applies_to_short_keys() -> None:
    # "codes" is 1 edit away from "codex", but short hotwords (< 6 compact
    # chars) only get case/spacing variant matching — common English words
    # must not be rewritten.
    corrected, changes = correct_hotwords("check the codes first", ["Codex"])
    assert corrected == "check the codes first"
    assert changes == []


def test_ascii_edit_distance_two_is_not_allowed_by_default() -> None:
    # cloud -> claude is 2 edits; must stay untouched so plain English "cloud"
    # keeps its meaning.
    corrected, changes = correct_hotwords("deploy to the cloud tonight", ["Claude"])
    assert corrected == "deploy to the cloud tonight"
    assert changes == []


def test_ascii_edit_distance_can_be_disabled() -> None:
    corrected, changes = correct_hotwords("把代码提交到 Githup 上, 用 CodeX", ["github", "Codex"], max_ascii_edits=0)
    assert "Githup" in corrected
    assert "CodeX" not in corrected
    assert changes == [("CodeX", "Codex")]


def test_no_changes_when_text_already_canonical() -> None:
    corrected, changes = correct_hotwords("用 Codex 和 Claude 开发 Recordian", ["Codex", "Claude", "Recordian"])
    assert changes == []
    assert corrected == "用 Codex 和 Claude 开发 Recordian"


def test_exact_lexicon_match_takes_precedence_over_fuzzy_match() -> None:
    # "target" matches "Target" exactly (case variant); "TargetX" is 1 edit
    # distance away. Exact match must win regardless of hotword list ordering.
    corrected_variant, changes_variant = correct_hotwords("run target now", ["TargetX", "Target"])
    assert corrected_variant == "run Target now"
    assert changes_variant == [("target", "Target")]

    # Already canonical "Target" must never be rewritten by a fuzzy match.
    corrected_canonical, changes_canonical = correct_hotwords("run Target now", ["TargetX", "Target"])
    assert corrected_canonical == "run Target now"
    assert changes_canonical == []


def test_english_sentence_does_not_swallow_later_hotword_variant() -> None:
    # "send to codex" matches one space-joining run whose compact key matches
    # no hotword; the word-level pass must still normalize the trailing
    # "codex" instead of leaving it swallowed by the sentence run.
    corrected, changes = correct_hotwords("send to codex review", ["Codex"], max_ascii_edits=0)
    assert corrected == "send to Codex review"
    assert changes == [("codex", "Codex")]


def test_multiword_hotword_variant_still_normalizes_after_phrase_pass() -> None:
    corrected, changes = correct_hotwords("试试 VIBE CODING 的效果", ["vibe coding"], max_ascii_edits=0)
    assert corrected == "试试 vibe coding 的效果"
    assert changes == [("VIBE CODING", "vibe coding")]


def test_word_pass_keeps_short_word_and_far_miss_protections() -> None:
    # "codes" (4 compact chars, 1 edit from "codex") stays untouched, and
    # "cloud" (2 edits from "claude") stays untouched — the extra pass must
    # not weaken the short-key and edit-distance guards.
    corrected, changes = correct_hotwords("check the codes in the cloud", ["Codex", "Claude"], max_ascii_edits=1)
    assert corrected == "check the codes in the cloud"
    assert changes == []


def test_cjk_homophone_is_not_forced() -> None:
    pytest.importorskip("pypinyin")
    text = "张征和张艳东讨论这个问题"
    corrected, changes = correct_hotwords(text, ["张拯", "张彦东"])
    assert corrected == text
    assert changes == []

    period = "今天十七度，屋里湿气很重"
    corrected, changes = correct_hotwords(period, ["时期", "时期", "时期"])
    assert corrected == period
    assert changes == []


def test_cjk_correct_term_is_not_rewritten() -> None:
    pytest.importorskip("pypinyin")
    corrected, changes = correct_hotwords("我跟张拯确认了方案", ["张拯"])
    assert corrected == "我跟张拯确认了方案"
    assert changes == []


def test_empty_input_and_empty_hotwords() -> None:
    assert correct_hotwords("", ["Codex"]) == ("", [])
    assert correct_hotwords("你好世界", []) == ("你好世界", [])


def test_parse_user_lexicon_splits_commas_and_replacements() -> None:
    from recordian.hotword_corrector import parse_user_lexicon

    hotwords, replacements = parse_user_lexicon(
        "Recordian, Claude\n张征 → 张拯\nCodeX -> Codex\n请把会议内容整理成要点。"
    )
    assert "Recordian" in hotwords
    assert "Claude" in hotwords
    assert "Codex" in hotwords
    assert "张拯" in hotwords
    assert ("张征", "张拯") in replacements
    assert ("CodeX", "Codex") in replacements
    assert "请把会议内容整理成要点。" not in hotwords


def test_parse_user_lexicon_ignores_long_prompt_sentences() -> None:
    from recordian.hotword_corrector import parse_user_lexicon

    hotwords, replacements = parse_user_lexicon("这是一段给识别模型的上下文说明文字没有逗号")
    assert hotwords == []
    assert replacements == []


def test_explicit_replacements_win_over_heuristic() -> None:
    corrected, changes = correct_hotwords(
        "回去开 CodeX 找张征",
        ["Codex", "张拯"],
        replacements=[("CodeX", "Codex"), ("张征", "张拯")],
    )
    assert "Codex" in corrected
    assert "张拯" in corrected
    assert "CodeX" not in corrected
    assert ("CodeX", "Codex") in changes
    assert ("张征", "张拯") in changes


def test_ascii_replacement_does_not_rewrite_inside_longer_word() -> None:
    from recordian.hotword_corrector import apply_lexicon_replacements

    corrected, changes = apply_lexicon_replacements("category catalog", [("cat", "dog")])
    assert corrected == "category catalog"
    assert changes == []


def test_ascii_replacement_works_next_to_chinese_without_touching_longer_words() -> None:
    corrected, changes = correct_hotwords(
        "用clawd的CLI，别改OpenClaw、myclawd和clawd_foo",
        ["Claude", "OpenClaw"],
        replacements=[("clawd", "Claude")],
    )
    assert corrected == "用Claude的CLI，别改OpenClaw、myclawd和clawd_foo"
    assert changes == [("clawd", "Claude")]


def test_mixed_script_alias_requires_complete_ascii_suffix() -> None:
    corrected, changes = correct_hotwords(
        "claw的c说错了，claw的cli和claw的code暂不替换",
        ["Claude", "OpenClaw"],
        replacements=[("claw的c", "Claude")],
    )
    assert corrected == "Claude说错了，claw的cli和claw的code暂不替换"
    assert changes == [("claw的c", "Claude")]
    versioned, _ = correct_hotwords(
        "claw的opus5.5很好",
        ["Claude"],
        replacements=[("claw的opus", "Claude的Opus"), ("claw的c", "Claude")],
    )
    assert versioned == "Claude的Opus5.5很好"


def test_protected_spans_skip_number_url_code_and_negation() -> None:
    corrected, changes = correct_hotwords(
        "气温十七度，见 https://example.com/CodeX 和 `CodeX`，不是CodeX，用 CodeX",
        ["Codex"],
        replacements=[("十七", "时期"), ("CodeX", "Codex")],
    )
    assert "十七" in corrected
    assert "https://example.com/CodeX" in corrected
    assert "`CodeX`" in corrected
    assert "不是CodeX" in corrected
    assert "用 Codex" in corrected
    assert ("十七", "时期") not in changes


def test_pinyin_candidates_are_ranked_not_applied() -> None:
    pytest.importorskip("pypinyin")
    from recordian.hotword_corrector import ambiguous_pinyin_span

    text = "看见石器"
    assert correct_hotwords(text, ["湿气", "时期", "时期"])[0] == text
    span = ambiguous_pinyin_span(text, ["湿气", "时期", "时期"], frequencies={"湿气": 1, "时期": 2})
    assert span is not None
    assert span["surface"] == "石器"
    assert span["candidates"] == ["时期", "湿气"]
    skipped = ambiguous_pinyin_span("今天十七度还有石器", ["时期"])
    assert skipped is not None
    assert skipped["surface"] == "石器"


def test_lexicon_from_args_merges_context_and_cli_hotwords() -> None:
    import argparse

    from recordian.hotword_corrector import compose_effective_hotwords, lexicon_from_args

    args = argparse.Namespace(
        hotword=["OpenClaw"],
        asr_context="Recordian, 张征 → 张拯",
        hotword_replacement=["Githup->GitHub"],
    )
    hotwords, replacements = lexicon_from_args(args)
    assert "OpenClaw" in hotwords
    assert "Recordian" in hotwords
    assert "张拯" in hotwords
    assert "GitHub" in hotwords
    assert ("张征", "张拯") in replacements
    assert ("Githup", "GitHub") in replacements
    assert compose_effective_hotwords(args) == hotwords


def test_indexed_hotwords_exact_oracle_equivalence() -> None:
    import random
    import re

    from recordian import hotword_corrector as hc

    def _ref_replace_outside_protected(text: str, replacements: list[tuple[str, str]]) -> tuple[str, list[tuple[str, str]]]:
        changes: list[tuple[str, str]] = []
        updated = text
        for src, dst in sorted(replacements, key=lambda pair: len(pair[0]), reverse=True):
            if not src or src == dst:
                continue
            ascii_src = src.isascii()
            needle = src.lower() if ascii_src else src
            search_from = 0
            while True:
                haystack = updated.lower() if ascii_src else updated
                index = haystack.find(needle, search_from)
                if index < 0:
                    break
                end = index + len(src)
                actual = updated[index:end]
                if actual == dst:
                    search_from = end
                    continue
                blocked = hc._overlaps(index, end, hc._protected_spans(updated))
                if ascii_src and not hc._ascii_bounded(updated, index, end):
                    blocked = True
                if hc._ascii_word_char(src[0]) and index > 0 and hc._ascii_word_char(updated[index - 1]):
                    blocked = True
                if (
                    not ascii_src
                    and hc._ascii_word_char(src[-1])
                    and end < len(updated)
                    and updated[end].isascii()
                    and (updated[end].isalpha() or updated[end] == "_")
                ):
                    blocked = True
                if blocked:
                    search_from = index + 1
                    continue
                updated = updated[:index] + dst + updated[end:]
                changes.append((actual, dst))
                search_from = index + len(dst)
        return updated, changes

    def _ref_ascii_pass(text: str, targets: list[tuple[str, str]], pattern: re.Pattern[str], max_edits: int, changes: list[tuple[str, str]]) -> str:
        repls: list[tuple[int, int, str]] = []
        protected = hc._protected_spans(text)
        for m in pattern.finditer(text):
            if hc._overlaps(m.start(), m.end(), protected):
                continue
            cand = m.group(0)
            ckey = hc._hotword_variant_key(cand)
            if not ckey:
                continue
            exact = False
            for tkey, canon in targets:
                if cand == canon:
                    exact = True
                    break
                if ckey == tkey:
                    repls.append((m.start(), m.end(), canon))
                    changes.append((cand, canon))
                    exact = True
                    break
            if exact:
                continue
            if max_edits > 0:
                for tkey, canon in targets:
                    allowed = hc._allowed_ascii_edits(tkey, max_edits)
                    if allowed and hc._levenshtein_at_most(ckey, tkey, allowed) <= allowed:
                        repls.append((m.start(), m.end(), canon))
                        changes.append((cand, canon))
                        break
        for start, end, canon in reversed(repls):
            text = text[:start] + canon + text[end:]
        return text

    def _ref_correct(text: str, hotwords: list[str], *, max_ascii_edits: int = 1, replacements: list[tuple[str, str]] | None = None) -> tuple[str, list[tuple[str, str]]]:
        if not text.strip():
            return text, []
        changes: list[tuple[str, str]] = []
        corrected = text
        if replacements:
            corrected, ch = _ref_replace_outside_protected(corrected, replacements)
            changes.extend(ch)
        if not hotwords:
            return corrected, changes
        ascii_terms, _ = hc._canonical_hotwords(hotwords)
        if ascii_terms:
            targets = [(hc._hotword_variant_key(t), t) for t in ascii_terms]
            corrected = _ref_ascii_pass(corrected, targets, hc._ASCII_RUN_RE, max_ascii_edits, changes)
            corrected = _ref_ascii_pass(corrected, targets, hc._ASCII_WORD_RE, max_ascii_edits, changes)
        return corrected, changes

    # Transposition trap (abcde vs bcdea must not match under edit=1), overlapping spans, tie-breaks, chained aliases
    edge_hws = ["AbcdeF", "BcdeaF", "Recordian", "OpenClaw", "TargetX", "Target", "Codex", "GitHub", "AlphaBeta", "AlphaBete"]
    edge_reps = [
        ("recodian", "Recordian"),
        ("clawd的c", "Claude"),
        ("foo", "BAR"),
        ("BAR", "Baz"),
        ("claw的opus", "Claude的Opus"),
        ("坏坏", "并未"),
    ]
    samples = [
        "用 bcdeaf 和 abcdef，不要 abcdef，foo_123.45 还有 https://Recordian.dev",
        "试试 target 和 targte 和 alphabeta，以及 clawd的cli 与 clawd的c",
        "foo foo 测试 `recodian` 与 claw的opus5.5 还有 Githup 和 githu 和 githup1",
        "send to codex 123 open claw and open_claw plus check the codes",
    ]
    rng = random.Random(42)
    toks = [
        "abcdef",
        "bcdeaf",
        "abcdefx",
        "acdef",
        "recodian",
        "Target",
        "target",
        "targtx",
        "githup",
        "githu",
        "githuppp",
        "open",
        "claw",
        "codex",
        "foo",
        "clawd的c",
        "claw的opus5.5",
        "不要",
        "坏坏",
        "123.45",
        "`Target`",
        "https://foo.bar/Target",
        "a_b_c",
        "中文",
        "，",
        " ",
    ]
    for _ in range(150):
        samples.append("".join(rng.choices(toks, k=rng.randint(4, 18))))

    for sample in samples:
        for ed in (0, 1, 2):
            got = correct_hotwords(sample, edge_hws, max_ascii_edits=ed, replacements=edge_reps)
            exp = _ref_correct(sample, edge_hws, max_ascii_edits=ed, replacements=edge_reps)
            assert got == exp, f"Oracle mismatch for {sample!r} ed={ed}: {got!r} != {exp!r}"


def test_hotword_and_pinyin_hotpath_speed_budget() -> None:
    import time

    from recordian.hotword_corrector import ambiguous_pinyin_span

    hws = (
        [f"HotWord{i}" for i in range(400)]
        + [f"北冥引擎{i}" for i in range(100)]
        + ["Recordian", "万有戏", "Orca", "北冥引擎", "Magpie", "SinkTalk", "Claude", "Codex", "Next.js", "GPT-4o"]
    )
    reps = [(f"typo{i}", f"HotWord{i}") for i in range(80)] + [("gostty", "Ghostty"), ("recodian", "Recordian"), ("clawd", "Claude")]
    txt = "我现在用 recodian 在 gostty 里写 clawd code，讨论北冥引擎、万有戏官网、next js 和 typo15 接口，不要 codex，参考 https://example.com/a/b 版本 2026。" * 10

    correct_hotwords(txt, hws, replacements=reps)
    ambiguous_pinyin_span(txt, hws)

    n = 100
    t0 = time.perf_counter()
    for _ in range(n):
        correct_hotwords(txt, hws, replacements=reps)
        ambiguous_pinyin_span(txt, hws)
    per_call_ms = (time.perf_counter() - t0) * 1000 / n
    assert per_call_ms < 2.0, f"Combined hotpath too slow: {per_call_ms:.3f} ms/call"


def test_fenced_block_followed_by_inline_backticks_stays_protected() -> None:
    text = "```python\ncodex_cli = 123\n``` `recodian open claw`"
    corrected, changes = correct_hotwords(
        text,
        ["Codex", "OpenClaw", "Recordian"],
        replacements=[("recodian", "Recordian"), ("open claw", "OpenClaw")],
    )
    assert corrected == text
    assert changes == []


def test_batch_replacement_respects_newly_created_protected_spans() -> None:
    out1, ch1 = correct_hotwords("坏坏坏坏", [], replacements=[("坏坏", "并未")])
    assert (out1, ch1) == ("并未坏坏", [("坏坏", "并未")])

    out2, ch2 = correct_hotwords("并好好", [], replacements=[("好", "未")])
    assert (out2, ch2) == ("并未好", [("好", "未")])

    out3, ch3 = correct_hotwords("x://foo-x", [], replacements=[("x", "http")])
    assert (out3, ch3) == ("http://foo-x", [("x", "http")])


def test_near_pinyin_recalls_first_syllable_variants() -> None:
    pytest.importorskip("pypinyin")
    from recordian.hotword_corrector import ambiguous_pinyin_span

    # First-syllable confusable initial (l/n) and fuzzy initial (z/zh) must still
    # recall when allow_near_pinyin=True (first-syllable pruning must stay off).
    span_ln = ambiguous_pinyin_span("打开兰极洲地图", ["南极洲"], allow_near_pinyin=True)
    assert span_ln is not None
    assert span_ln["surface"] == "兰极洲"
    assert span_ln["candidates"] == ["南极洲"]

    span_zh = ambiguous_pinyin_span("查看自适库文档", ["知识库"], allow_near_pinyin=True)
    assert span_zh is not None
    assert span_zh["surface"] == "自适库"
    assert span_zh["candidates"] == ["知识库"]

    # Exact mode (allow_near_pinyin=False) must still reject first-syllable near misses.
    assert ambiguous_pinyin_span("打开兰极洲地图", ["南极洲"], allow_near_pinyin=False) is None
