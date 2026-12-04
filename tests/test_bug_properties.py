"""Shrinking property-based tests turning historical Recordian bugs and counterexamples into universal invariants."""

from __future__ import annotations

import importlib.util
import math
import random
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import TypeVar

import pytest

from recordian import hotword_corrector as hc
from recordian.continuous_dictation import join_raw_tail
from recordian.duration_guard import (
    CONFUCIUS_RECORDING_LIMIT_S,
    CONTINUOUS_HELD_TAIL_CHARS,
    CONTINUOUS_SILENCE_ABS_MAX,
    CONTINUOUS_SILENCE_ABS_MIN,
    AdaptiveSilenceMeter,
    clamp_oneshot_duration_s,
)
from recordian.lexicon.privacy import endpoint_locality, filter_entries_for_endpoint
from recordian.lexicon.schema import CLASSIFICATION_RANK, LexiconEntry, classification_rank
from recordian.local_auth import require_private_bind
from recordian.providers.confucius_asr import strip_prompt_echo
from recordian.realtime_asr import _split_held_tail
from recordian.recommended_profile import CREDENTIAL_KEYS
from recordian.semif_judge import interpret_choice
from recordian.settings_draft import FLOATS, INTEGERS, SettingsDraft, _parse_number
from recordian.spoken_formatting import format_spoken_text
from recordian.text_cleanup import _dedupe_repeats, _revision_delta, _stable_prefix_delta

T = TypeVar("T")
SERVER_PATH = Path(__file__).resolve().parent.parent / "server" / "confucius_streaming_server.py"


def _load_server():
    spec = importlib.util.spec_from_file_location("confucius_streaming_server_prop", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _shrink_str(s: str) -> list[str]:
    if len(s) <= 1:
        return [""] if s else []
    half = len(s) // 2
    out = [s[:half], s[half:]]
    if len(s) <= 8:
        out.extend(s[:i] + s[i + 1 :] for i in range(len(s)))
    return out


def _shrink_sequence(items: list[T]) -> list[list[T]]:
    if not items:
        return []
    if len(items) == 1:
        return [[]]
    half = len(items) // 2
    return [items[:half], items[half:], items[1:], items[:-1]]


def _forall(
    gen: Callable[[random.Random], T],
    prop: Callable[[T], None],
    *,
    trials: int = 200,
    seed: int = 20261204,
    shrink: Callable[[T], list[T]] | None = None,
) -> None:
    """Deterministic seeded property runner with counterexample shrinking."""
    rng = random.Random(seed)
    for trial in range(trials):
        sample = gen(rng)
        try:
            prop(sample)
        except Exception as exc:
            best = sample
            best_exc = exc
            if shrink is not None:
                improved = True
                while improved:
                    improved = False
                    for cand in shrink(best):
                        try:
                            prop(cand)
                        except Exception as cand_exc:
                            best = cand
                            best_exc = cand_exc
                            improved = True
                            break
            raise AssertionError(
                f"Property failed at trial {trial} (seed={seed}); shrunk counterexample={best!r}: {best_exc}"
            ) from best_exc


# ---------------------------------------------------------------------------
# 1. Native UTF-8 boundary split recovery (8bac3ae)
# ---------------------------------------------------------------------------


def test_property_utf8_safe_generate_recovers_all_cjk_splits() -> None:
    srv = _load_server()
    vocab = "中文北冥引擎万有戏醒客说话识别测试abc123"

    def gen(rng: random.Random) -> tuple[str, int]:
        s = "".join(rng.choices(vocab, k=rng.randint(2, 12)))
        raw_bytes = s.encode("utf-8")
        cut = rng.randint(1, max(1, len(raw_bytes) - 1))
        return s, cut

    def prop(case: tuple[str, int]) -> None:
        full_text, cut = case
        raw_bytes = full_text.encode("utf-8")

        class _SplittingInner:
            def generate(self, prompts, sampling_params=None, use_tqdm=False):
                budget = sampling_params.max_tokens
                delta = budget - 8
                end_byte = min(len(raw_bytes), cut + max(0, delta))
                if delta < 0:
                    # Trim back until valid UTF-8 prefix or empty
                    pos = max(0, cut + delta)
                    piece = raw_bytes[:pos].decode("utf-8", errors="ignore")
                    return [SimpleNamespace(outputs=[SimpleNamespace(text=piece)])]
                text = raw_bytes[:end_byte].decode("utf-8")
                return [SimpleNamespace(outputs=[SimpleNamespace(text=text)])]

        proxy = srv._Utf8SafeGenerateProxy(_SplittingInner())
        out = proxy.generate(["p"], sampling_params=SimpleNamespace(max_tokens=8), use_tqdm=False)
        recovered = out[0].outputs[0].text
        assert isinstance(recovered, str)
        assert "\ufffd" not in recovered
        assert full_text.encode("utf-8").startswith(recovered.encode("utf-8"))

    _forall(gen, prop, trials=200, seed=101)


# ---------------------------------------------------------------------------
# 2. Confucius prompt echo hallucination stripping (ec5aedd)
# ---------------------------------------------------------------------------


def test_property_strip_prompt_echo_idempotent_and_safe() -> None:
    prompt_terms = ["Recordian", "北冥引擎", "Orca", "SinkTalk", "Magpie", "Jev", "万有戏"]
    utterances = ["我想优化这个模块", "明天开会讨论一下", "好的没问题", "把服务重启一下"]

    def gen(rng: random.Random) -> str:
        header = rng.choice(["热词参考：", "常用词参考：", ""])
        k = rng.randint(3, 6)
        chosen = prompt_terms[:k]
        sep = rng.choice(["、", "，", ", "])
        echo = header + sep.join(chosen)
        tail = rng.choice(utterances)
        return rng.choice([f"{echo}。{tail}", f"{tail} {echo}", f"{echo}"])

    def prop(text: str) -> None:
        once = strip_prompt_echo(text, prompt_terms)
        twice = strip_prompt_echo(once, prompt_terms)
        assert once == twice
        assert "热词参考：" not in once
        assert "常用词参考：" not in once
        assert "Recordian、北冥引擎、Orca" not in once

    _forall(gen, prop, trials=200, seed=102, shrink=_shrink_str)


# ---------------------------------------------------------------------------
# 3. Hotword protection, idempotence, CJK guard, and oracle parity (718aba6, 10429b5)
# ---------------------------------------------------------------------------


def test_property_hotword_protection_and_idempotence() -> None:
    hotwords = ["Recordian", "OpenClaw", "Next.js", "GPT-4o", "Codex", "GitHub", "时期", "湿气", "北冥引擎"]
    reps = [("recodian", "Recordian"), ("clawd的c", "Claude"), ("十七", "时期")]
    protected_tokens = [
        "https://codex.dev/recodian?a=1",
        "dev@recodian.org",
        "`recodian open claw`",
        "```python\ncodex_cli = 123\n```",
        "my_codex_fn(recodian)",
        "123.45",
        "二零二六",
        "十七",
        "不要 codex",
    ]
    free_tokens = ["open claw", "recodian", "next js", "gpt 4o", "githup", "石器", "中文句子", " "]

    def gen(rng: random.Random) -> tuple[list[str], list[str]]:
        prot = rng.sample(protected_tokens, k=rng.randint(1, 3))
        free = rng.choices(free_tokens, k=rng.randint(2, 6))
        parts = prot + free
        rng.shuffle(parts)
        return prot, parts

    def prop(case: tuple[list[str], list[str]]) -> None:
        prot, parts = case
        text = " ".join(parts)
        once, _ = hc.correct_hotwords(text, hotwords, replacements=reps)
        twice, changes2 = hc.correct_hotwords(once, hotwords, replacements=reps)
        assert twice == once
        assert changes2 == []
        for literal in prot:
            assert literal in once

        # Pure CJK hotwords without replacements must never mutate prose.
        cjk_only_out, cjk_ch = hc.correct_hotwords(text, ["时期", "湿气", "北冥引擎"])
        assert cjk_only_out == text
        assert cjk_ch == []

    _forall(gen, prop, trials=200, seed=103)


# ---------------------------------------------------------------------------
# 4. Streaming delta, stable prefix, and held-tail round-trips (b1b487a, dce9d50)
# ---------------------------------------------------------------------------


def test_property_streaming_deltas_and_held_tail_exactness() -> None:
    alphabet = ["你", "好", "世", "界", "a", "b", "c", "1", "2", "3", ".", "/", " ", "百"]

    def gen(rng: random.Random) -> tuple[str, str]:
        s1 = "".join(rng.choices(alphabet, k=rng.randint(0, 40)))
        s2 = "".join(rng.choices(alphabet, k=rng.randint(0, 40)))
        return s1, s2

    def prop(pair: tuple[str, str]) -> None:
        old, new = pair
        bs, app = _revision_delta(old, new)
        assert 0 <= bs <= len(old)
        rebuilt = (old[:-bs] if bs > 0 else old) + app
        assert rebuilt == new

        # _stable_prefix_delta never shrinks already committed text
        if old:
            committed = old[: len(old) // 2]
            if new.startswith(committed):
                new_committed, delta = _stable_prefix_delta(
                    previous_hypothesis=old,
                    committed_text=committed,
                    current_hypothesis=new,
                )
                assert new_committed == committed + delta
                assert new_committed.startswith(committed)
                assert new.startswith(new_committed)

        # _split_held_tail partitions text without dropping a single code point
        long_s = old + new + "123456"
        prefix, held = _split_held_tail(long_s)
        assert prefix + held == long_s
        assert len(held) <= CONTINUOUS_HELD_TAIL_CHARS

        # join_raw_tail identity elements
        assert join_raw_tail(old, "") == old
        assert join_raw_tail("", new) == new
        joined = join_raw_tail(old, new)
        assert len(joined) >= max(len(old), len(new))

    _forall(gen, prop, trials=250, seed=104)


# ---------------------------------------------------------------------------
# 5. Spoken formatting & repeat deduplication idempotence (56b5000, 616817b)
# ---------------------------------------------------------------------------


def test_property_spoken_formatting_and_dedupe_idempotence() -> None:
    chunks = [
        "一百二十三",
        "百分之五十",
        "三点五",
        "二零二六年",
        "十七",
        "www点example点com",
        "https://a.example.com/一百",
        "`一百二十三`",
        "测试一下",
        "好的好的",
        "123456",
        "。",
        " ",
    ]

    def gen(rng: random.Random) -> str:
        return "".join(rng.choices(chunks, k=rng.randint(1, 7)))

    def prop(text: str) -> None:
        f1 = format_spoken_text(text)
        f2 = format_spoken_text(f1)
        assert f1 == f2
        for lit in ("https://a.example.com/一百", "`一百二十三`"):
            if lit in text:
                assert lit in f1

        d1 = _dedupe_repeats(text)
        d2 = _dedupe_repeats(d1)
        assert d1 == d2
        assert len(d1) <= len(text)

    _forall(gen, prop, trials=200, seed=105, shrink=_shrink_str)


# ---------------------------------------------------------------------------
# 6. Duration guard & AdaptiveSilenceMeter numerical safety (counterexamples #2 & #3)
# ---------------------------------------------------------------------------


def test_property_duration_guard_and_silence_meter_finite_safety() -> None:
    def gen(rng: random.Random) -> tuple[list[float], float | None]:
        specials = [float("nan"), float("inf"), float("-inf"), -1.0, 0.0, 0.0001, 0.5, 1e6]
        seq = [rng.choice(specials) if rng.random() < 0.35 else rng.uniform(0.0, 0.2) for _ in range(rng.randint(1, 15))]
        dur_choices: list[float | None] = [None, float("nan"), float("inf"), float("-inf"), rng.uniform(-5.0, 60.0)]
        return seq, rng.choice(dur_choices)

    def prop(case: tuple[list[float], float | None]) -> None:
        seq, dur = case
        meter = AdaptiveSilenceMeter()
        for val in seq:
            out = meter.observe(val)
            if not math.isfinite(val):
                assert out is False
            if meter.noise_floor is not None:
                assert math.isfinite(meter.noise_floor)
                assert meter.noise_floor >= 0.0
            assert math.isfinite(meter.threshold)
            assert CONTINUOUS_SILENCE_ABS_MIN <= meter.threshold <= CONTINUOUS_SILENCE_ABS_MAX

        clamped = clamp_oneshot_duration_s("confucius-asr", dur)
        assert clamped is not None
        assert math.isfinite(clamped)
        assert clamped <= CONFUCIUS_RECORDING_LIMIT_S

    _forall(gen, prop, trials=250, seed=106)


# ---------------------------------------------------------------------------
# 7. Privacy ceiling, local auth, and SettingsDraft security invariants (4941cf4, #1 & #4)
# ---------------------------------------------------------------------------


def test_property_privacy_auth_and_settings_draft_invariants() -> None:
    fail_closed_endpoints = [
        "http://0.0.0.0:8000",
        "http://[::]:8000",
        "http://[::ffff:0.0.0.0]:8000",
        "http://[::ffff:169.254.169.254]:80",
        "http://[::ffff:8.8.8.8]:443",
        "http://169.254.169.254/latest",
        "http://fe80::1",
        "http://ff02::1",
        "http://127.0.0.1@evil.com/v1",
        "http://evil.com#127.0.0.1",
        "http://localhost.evil.com/v1",
        "http://100.128.0.1:8000",
        "file:///etc/passwd",
        ":::bad",
    ]
    entries = [
        LexiconEntry(term="pub", classification="public"),
        LexiconEntry(term="int", classification="internal"),
        LexiconEntry(term="conf", classification="confidential"),
        LexiconEntry(term="own", classification="owner_only"),
    ]

    for ep in fail_closed_endpoints:
        assert endpoint_locality(ep) == "external", f"Expected external fail-closed for {ep!r}"
        filtered = filter_entries_for_endpoint(entries, provider="http-cloud", endpoint=ep)
        assert [e.term for e in filtered] == ["pub"]

    def gen_filter(rng: random.Random) -> tuple[str, str, str | None]:
        ep = rng.choice(fail_closed_endpoints + ["http://127.0.0.1:8321", "http://192.168.5.10:8000", ""])
        prov = rng.choice(["http-cloud", "confucius-asr", "local"])
        exp = rng.choice([None, "public", "internal", "confidential", "owner_only", "bogus_unknown"])
        return prov, ep, exp

    def prop_filter(case: tuple[str, str, str | None]) -> None:
        prov, ep, exp = case
        filtered = filter_entries_for_endpoint(entries, provider=prov, endpoint=ep, explicit_max_classification=exp)
        if exp is not None:
            exp_norm = exp.strip().lower()
            cap = CLASSIFICATION_RANK[exp_norm] if exp_norm in CLASSIFICATION_RANK else CLASSIFICATION_RANK["public"]
            for item in filtered:
                assert classification_rank(item.classification) <= cap

    _forall(gen_filter, prop_filter, trials=200, seed=107)

    # Non-loopback host requires BOTH non-empty token AND TLS
    for host in ("0.0.0.0", "::", "192.168.1.5", "example.com"):
        with pytest.raises(ValueError):
            require_private_bind(host, "", encrypted=False)
        with pytest.raises(ValueError):
            require_private_bind(host, "", encrypted=True)
        with pytest.raises(ValueError):
            require_private_bind(host, "tok", encrypted=False)

    # SettingsDraft rejects bools on numeric fields, rejects credentials, and cancel() resets dirty
    defaults = {
        "cooldown_ms": 300,
        "duration": 15.0,
        "hotkey": "<ctrl_r>",
        "asr_api_key": "secret",
    }
    draft = SettingsDraft({"cooldown_ms": 300, "duration": 15.0, "hotkey": "<ctrl_r>", "asr_api_key": "secret"}, defaults)
    for num_key in sorted(INTEGERS | FLOATS):
        for bval in (True, False):
            with pytest.raises(ValueError):
                _parse_number(num_key, bval)
    for cred in CREDENTIAL_KEYS:
        with pytest.raises(ValueError):
            draft.set(cred, "overwrite")
    draft.set("duration", True)
    assert "duration" in draft.errors()
    assert draft.dirty is True
    draft.cancel()
    assert draft.dirty is False
    assert draft.values == draft.saved


# ---------------------------------------------------------------------------
# 8. SemIf / Jev probability gate soundness
# ---------------------------------------------------------------------------


def test_property_semif_interpret_choice_soundness() -> None:
    options = {"keep": "原词", "c0": "候选A", "c1": "候选B"}
    weird_nums: list[object] = [
        -0.5,
        0.0,
        0.5,
        0.699,
        0.70,
        0.85,
        1.0,
        1.2,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        "0.9",
        None,
    ]

    def gen(rng: random.Random) -> dict[str, object]:
        choice = rng.choice(["keep", "c0", "c1", "c99", "", None])
        probs = {k: rng.choice(weird_nums) for k in ("keep", "c0", "c1") if rng.random() > 0.1}
        if rng.random() < 0.15:
            probs["extra"] = 0.99
        return {"choice": choice, "probabilities": probs}

    def prop(payload: dict[str, object]) -> None:
        res = interpret_choice(options, payload)
        if res is None:
            return
        assert res == payload["choice"]
        assert res in options
        raw_probs = payload["probabilities"]
        assert isinstance(raw_probs, dict)
        assert set(raw_probs.keys()) == set(options.keys())
        parsed: list[float] = []
        for v in raw_probs.values():
            assert not isinstance(v, bool)
            assert isinstance(v, (int, float))
            fv = float(v)
            assert math.isfinite(fv) and 0.0 <= fv <= 1.0
            parsed.append(fv)
        chosen_p = float(raw_probs[res])  # type: ignore[arg-type]
        others = [float(raw_probs[k]) for k in options if k != res]  # type: ignore[arg-type]
        assert chosen_p >= 0.70
        assert chosen_p - max(others) >= 0.20

    _forall(gen, prop, trials=250, seed=108)
