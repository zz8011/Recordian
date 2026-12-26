"""Deterministic hotword correction for ASR output.

Runs after ASR and before LLM refine. Two strategies:

- ASCII hotwords: variant matching that is insensitive to case, spacing and
  ``._-`` separators (``CodeX`` → ``Codex``), plus a conservative edit-distance
  pass for near-miss spellings (``SPARK`` → ``SPARC``). Edit-distance only
  applies to hotwords whose compact form is at least 6 chars, so short common
  English words (``code`` vs ``codex``) are never rewritten.
- CJK hotwords are not rewritten from toneless pinyin. ``时期`` must not
  replace ``十七`` or ``湿气``. Same-pinyin windows are only reported as
  ambiguous spans for a later bounded judge. Explicit ``错词→正词`` still
  applies immediately, outside protected numbers, URLs, code, and negation.

Every replacement is returned so callers can log/inspect what changed.
"""

from __future__ import annotations

import os
import re
from bisect import bisect_right
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from operator import methodcaller
from typing import Any

# ASCII runs may join words with spaces so multiword hotwords ("vibe
# coding") normalize as one phrase; runs without spaces stay single tokens.
_ASCII_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[ ._-][A-Za-z0-9]+)*")
# Word-level runs for the follow-up pass: a whole-phrase run whose compact
# key matches no hotword must not swallow a sentence-level hotword variant
# ("send to codex" would otherwise keep the lowercase "codex").
_ASCII_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)*")
_CJK_RUN_RE = re.compile(r"[一-鿿]+")
_CJK_CHAR_RE = re.compile(r"^[一-鿿]+$")
_VARIANT_RE = re.compile(r"[\s._-]+")
_VARIANT_TRANS = str.maketrans("", "", " \t\n\r\f\v._-")
_ASCII_LOWER_TRANS = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

# Conservative boundaries for what we consider a correctable hotword.
_MIN_TERM_LEN = 2
_MAX_TERM_LEN = 32
# Edit-distance is only allowed for compact ASCII keys of this length or more.
_ASCII_EDIT_MIN_LEN = 6
# CJK homophone matching is bounded to sane hotword lengths.
_CJK_MIN_LEN = 2
_CJK_MAX_LEN = 8
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_BACKTICK_RE = re.compile(r"`[^`\n]+`")
_CODE_FENCE_OR_BACKTICK_RE = re.compile(r"```.*?```|`[^`\n]+`", re.DOTALL)
_CODE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\([^)\n]*\)|\b[A-Za-z]+_[A-Za-z0-9_]+\b")
_LATIN_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
_CJK_NUM_RE = re.compile(r"[零〇一二两三四五六七八九十百千万亿]{2,}")
_NEGATION_RE = re.compile(
    r"(?:不要|不是|没有|不可以|不会|不能|并未|并不|别|不|没)\s*"
    r"([A-Za-z][A-Za-z0-9]*(?:[ ._-][A-Za-z0-9]+)*|[一-鿿]{1,8})"
)
_BATCH_PROTECTED_DELIMS = frozenset("`_(:/.@ \t\r\n")
_BATCH_SHIFT_UNSAFE_DELIMS = frozenset("`_(:/.@ \t\r\n,")
_BATCH_CJK_NUM_CHARS = frozenset("零〇一二两三四五六七八九十百千万亿")
_BATCH_NEGATION_CHARS = frozenset("不要是没有可以会能并未别")
_ASCII_WORD_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_ASCII_LETTER_OR_UNDERSCORE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_MATCH_SPAN = re.Match.span
_MATCH_SPAN_GROUP1 = methodcaller("span", 1)
_MISSING = object()


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < stop and begin < end for begin, stop in spans)


def _overlaps_sorted(start: int, end: int, spans: list[tuple[int, int]], starts: list[int]) -> bool:
    if not spans or start >= end:
        return False
    idx = bisect_right(starts, end - 1) - 1
    if idx < 0:
        return False
    return spans[idx][1] > start


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if len(spans) <= 1:
        return spans
    spans.sort()
    merged: list[tuple[int, int]] = [spans[0]]
    for begin, stop in spans[1:]:
        prev_b, prev_s = merged[-1]
        if begin <= prev_s:
            if stop > prev_s:
                merged[-1] = (prev_b, stop)
        else:
            merged.append((begin, stop))
    return merged


def _shift_protected_spans(
    spans: list[tuple[int, int]],
    edits: list[tuple[int, int, int]],
) -> tuple[list[tuple[int, int]], list[int]]:
    """Shift disjoint sorted protected spans after non-overlapping *(start, end, new_len)* edits."""
    if not spans or not edits:
        return spans, [b for b, _ in spans]
    shifted: list[tuple[int, int]] = []
    starts: list[int] = []
    delta = 0
    e_idx = 0
    num_edits = len(edits)
    for sb, se in spans:
        while e_idx < num_edits and edits[e_idx][1] <= sb:
            es, ee, new_len = edits[e_idx]
            delta += new_len - (ee - es)
            e_idx += 1
        nb = sb + delta
        shifted.append((nb, se + delta))
        starts.append(nb)
    return shifted, starts


def _protected_spans_with_starts(text: str) -> tuple[list[tuple[int, int]], list[int]]:
    """Return sorted disjoint protected spans paired with their start offsets."""
    # map(re.Match.span, ...) keeps span extraction in C: this runs on every utterance.
    spans: list[tuple[int, int]] = []
    if "`" in text:
        spans.extend(map(_MATCH_SPAN, _CODE_FENCE_OR_BACKTICK_RE.finditer(text)))
    if "://" in text or (("." in text) and ("w" in text or "W" in text)):
        spans.extend(map(_MATCH_SPAN, _URL_RE.finditer(text)))
    if "@" in text:
        spans.extend(map(_MATCH_SPAN, _EMAIL_RE.finditer(text)))
    if "_" in text or "(" in text:
        spans.extend(map(_MATCH_SPAN, _CODE_RE.finditer(text)))
    spans.extend(map(_MATCH_SPAN, _LATIN_NUM_RE.finditer(text)))
    spans.extend(map(_MATCH_SPAN, _CJK_NUM_RE.finditer(text)))
    spans.extend(map(_MATCH_SPAN_GROUP1, _NEGATION_RE.finditer(text)))
    merged = _merge_spans(spans)
    return merged, [b for b, _ in merged]


def _protected_spans(text: str) -> list[tuple[int, int]]:
    """Ranges that deterministic replacement and pinyin candidates must not touch."""
    spans, _starts = _protected_spans_with_starts(text)
    return spans


def _ascii_word_char(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char == "_")


def _ascii_bounded(text: str, start: int, end: int) -> bool:
    # Chinese characters are Unicode-alphanumeric, but they are valid word
    # neighbours in a mixed-language sentence (clawd的CLI). Only ASCII word
    # characters should block an ASCII alias inside a longer identifier.
    before_ok = start == 0 or not _ascii_word_char(text[start - 1])
    after_ok = end == len(text) or not _ascii_word_char(text[end])
    return before_ok and after_ok


def _hotword_variant_key(token: str) -> str:
    s = str(token).casefold()
    if s.isascii():
        return s.translate(_VARIANT_TRANS)
    return _VARIANT_RE.sub("", s)


def _hotword_preference_rank(token: str) -> tuple[int, int, str]:
    text = str(token)
    compact = text.translate(_VARIANT_TRANS) if text.isascii() else _VARIANT_RE.sub("", text)
    has_upper = any(ch.isalpha() and ch.isupper() for ch in text)
    has_lower = any(ch.isalpha() and ch.islower() for ch in text)
    if compact == text and has_upper and has_lower:
        bucket = 0
    elif compact == text and has_upper:
        bucket = 1
    elif compact == text:
        bucket = 2
    else:
        bucket = 3
    return (bucket, len(text), text)


def _levenshtein_at_most(a: str, b: str, max_edits: int) -> int:
    """Levenshtein distance with early exit; returns max_edits + 1 when exceeded."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > max_edits:
        return max_edits + 1
    if not a or not b:
        return max(len(a), len(b))

    previous = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        current = [i]
        row_min = i
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            value = min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + cost,
            )
            current.append(value)
            if value < row_min:
                row_min = value
        if row_min > max_edits:
            return max_edits + 1
        previous = current
    return previous[-1]


@lru_cache(maxsize=4096)
def _pinyin_sequence_cached(text: str) -> tuple[str, ...] | None:
    """Return cached lowercase pinyin syllables for a CJK string, None if unavailable."""
    try:
        from pypinyin import Style, lazy_pinyin
    except ModuleNotFoundError:
        return None
    try:
        return tuple(syllable.lower() for syllable in lazy_pinyin(text, style=Style.NORMAL, errors="ignore"))
    except Exception:
        return None


def _pinyin_sequence(text: str) -> tuple[str, ...] | None:
    if not text:
        return ()
    return _pinyin_sequence_cached(text)


def _canonical_hotwords(hotwords: list[str]) -> tuple[list[str], list[str]]:
    """Dedupe hotwords by variant key and split into (ascii, cjk) canonical forms."""
    grouped: dict[str, list[str]] = {}
    order: list[str] = []
    for raw in hotwords:
        token = str(raw).strip()
        if not token or len(token) < _MIN_TERM_LEN or len(token) > _MAX_TERM_LEN:
            continue
        key = _hotword_variant_key(token)
        if not key:
            continue
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(token)

    ascii_terms: list[str] = []
    cjk_terms: list[str] = []
    for key in order:
        canonical = min(grouped[key], key=_hotword_preference_rank)
        if canonical.isascii():
            ascii_terms.append(canonical)
        elif _CJK_CHAR_RE.match(canonical) and _CJK_MIN_LEN <= len(canonical) <= _CJK_MAX_LEN:
            cjk_terms.append(canonical)
    return ascii_terms, cjk_terms


def _allowed_ascii_edits(compact_key: str, max_ascii_edits: int) -> int:
    if max_ascii_edits <= 0:
        return 0
    if len(compact_key) < _ASCII_EDIT_MIN_LEN:
        return 0
    return max_ascii_edits


@dataclass(frozen=True, slots=True)
class _AsciiHotwordIndex:
    """Pre-compiled exact + multi-word + SymSpell 1-delete index preserving lexicon priority order."""

    targets: tuple[tuple[str, str], ...]
    exact_map: dict[str, str]
    multiword_exact_map: dict[int, dict[str, str]]
    multiword_lengths: tuple[int, ...]
    multiword_first_words: frozenset[str]
    full_eligible: dict[str, tuple[int, str]]
    del1_index: dict[str, list[tuple[int, str, str]]]
    by_len_eligible: dict[int, list[tuple[int, str, str]]]
    min_eligible_len: int
    max_eligible_len: int


def _build_ascii_index(ascii_terms: list[str] | tuple[str, ...]) -> _AsciiHotwordIndex:
    targets = tuple((_hotword_variant_key(term), term) for term in ascii_terms)
    exact_map: dict[str, str] = {}
    multiword_exact_map: dict[int, dict[str, str]] = {}
    multiword_first_words: set[str] = set()
    full_eligible: dict[str, tuple[int, str]] = {}
    del1_index: dict[str, list[tuple[int, str, str]]] = {}
    by_len_eligible: dict[int, list[tuple[int, str, str]]] = {}
    min_len = 1 << 30
    max_len = 0

    for idx, (tkey, canonical) in enumerate(targets):
        if tkey not in exact_map:
            exact_map[tkey] = canonical
        if " " in canonical:
            words = _ASCII_WORD_RE.findall(canonical)
            if len(words) >= 2:
                multiword_exact_map.setdefault(len(words), {}).setdefault(tkey, canonical)
                multiword_first_words.add(_hotword_variant_key(words[0]))
        tlen = len(tkey)
        if tlen < _ASCII_EDIT_MIN_LEN:
            continue
        if tlen < min_len:
            min_len = tlen
        if tlen > max_len:
            max_len = tlen
        full_eligible[tkey] = (idx, canonical)
        by_len_eligible.setdefault(tlen, []).append((idx, tkey, canonical))
        seen_dels: set[str] = set()
        for pos in range(tlen):
            d = tkey[:pos] + tkey[pos + 1 :]
            if d in seen_dels:
                continue
            seen_dels.add(d)
            del1_index.setdefault(d, []).append((idx, tkey, canonical))

    return _AsciiHotwordIndex(
        targets=targets,
        exact_map=exact_map,
        multiword_exact_map=multiword_exact_map,
        multiword_lengths=tuple(sorted(multiword_exact_map, reverse=True)),
        multiword_first_words=frozenset(multiword_first_words),
        full_eligible=full_eligible,
        del1_index=del1_index,
        by_len_eligible=by_len_eligible,
        min_eligible_len=min_len,
        max_eligible_len=max_len,
    )


@lru_cache(maxsize=64)
def _compile_hotword_index(hotwords_key: tuple[str, ...]) -> _AsciiHotwordIndex:
    ascii_terms, _cjk_terms = _canonical_hotwords(list(hotwords_key))
    return _build_ascii_index(ascii_terms)


def _match_fuzzy_1(index: _AsciiHotwordIndex, candidate_key: str) -> str | None:
    """Find earliest-listed hotword within Levenshtein distance 1 (exact equivalence)."""
    if not index.full_eligible:
        return None
    cand_len = len(candidate_key)
    if cand_len < index.min_eligible_len - 1 or cand_len > index.max_eligible_len + 1:
        return None

    best_idx = 1 << 30
    best_canon: str | None = None

    # Case 1: target has 1 extra char -> candidate_key is a 1-delete of target.
    for idx, _tkey, canon in index.del1_index.get(candidate_key, ()):
        best_idx = idx
        best_canon = canon
        break  # del1_index lists are inserted in strictly ascending idx order.

    # Case 2 & 3: candidate has 1 extra char (insertion) OR 1 substitution (same length, Hamming == 1).
    seen_dels: set[str] = set()
    for i in range(cand_len):
        d = candidate_key[:i] + candidate_key[i + 1 :]
        if d in seen_dels:
            continue
        seen_dels.add(d)
        hit = index.full_eligible.get(d)
        if hit is not None and hit[0] < best_idx:
            best_idx = hit[0]
            best_canon = hit[1]
        for idx, tkey, canon in index.del1_index.get(d, ()):
            if idx >= best_idx:
                break
            if len(tkey) == cand_len:
                diffs = 0
                for a, b in zip(candidate_key, tkey, strict=True):
                    if a != b:
                        diffs += 1
                        if diffs > 1:
                            break
                if diffs == 1:
                    best_idx = idx
                    best_canon = canon
                    break
    return best_canon


def _match_fuzzy_general(index: _AsciiHotwordIndex, candidate_key: str, max_ascii_edits: int) -> str | None:
    if not index.full_eligible or max_ascii_edits <= 0:
        return None
    if max_ascii_edits == 1:
        return _match_fuzzy_1(index, candidate_key)
    cand_len = len(candidate_key)
    lo = max(_ASCII_EDIT_MIN_LEN, cand_len - max_ascii_edits)
    hi = cand_len + max_ascii_edits
    best_idx = 1 << 30
    best_canon: str | None = None
    for length in range(lo, hi + 1):
        for idx, tkey, canon in index.by_len_eligible.get(length, ()):
            if idx >= best_idx:
                break
            if _levenshtein_at_most(candidate_key, tkey, max_ascii_edits) <= max_ascii_edits:
                best_idx = idx
                best_canon = canon
                break
    return best_canon


def _correct_ascii_indexed(
    text: str,
    index: _AsciiHotwordIndex,
    *,
    max_ascii_edits: int,
    changes: list[tuple[str, str]],
    protected_cache: tuple[list[tuple[int, int]], list[int]] | None = None,
) -> str:
    if not index.targets:
        return text

    exact_map = index.exact_map
    memo: dict[str, str | None] = {}
    pending_whole: list[tuple[int, int, str, str]] = []
    spaced_runs: list[tuple[int, int, str]] = []

    for match in _ASCII_RUN_RE.finditer(text):
        run = match.group(0)
        replacement = memo.get(run, _MISSING)
        if replacement is _MISSING:
            candidate_key = run.lower().translate(_VARIANT_TRANS)
            canonical = exact_map.get(candidate_key) if candidate_key else None
            if canonical is None and max_ascii_edits > 0:
                fuzzy_hit = _match_fuzzy_general(index, candidate_key, max_ascii_edits)
                if fuzzy_hit is not None and not (
                    " " in run and " " not in fuzzy_hit and any(len(tok) == 1 for tok in run.split())
                ):
                    canonical = fuzzy_hit
            memo[run] = canonical
            replacement = canonical
        if replacement is not None and replacement != run:
            pending_whole.append((match.start(), match.end(), run, replacement))  # type: ignore[arg-type]
        elif " " in run:
            spaced_runs.append((match.start(), match.end(), run))

    spans_cache = protected_cache
    whole_edits: list[tuple[int, int, str]] = []
    whole_changes: list[tuple[str, str]] = []
    if pending_whole:
        if spans_cache is None:
            spans_cache = _protected_spans_with_starts(text)
        spans, starts = spans_cache
        for start, end, run, canonical in pending_whole:
            if spans and _overlaps_sorted(start, end, spans, starts):
                if " " in run:
                    spaced_runs.append((start, end, run))
                continue
            whole_edits.append((start, end, canonical))
            whole_changes.append((run, canonical))
    if len(spaced_runs) > 1 and pending_whole:
        spaced_runs.sort()

    mw_edits: list[tuple[int, int, str]] = []
    mw_changes: list[tuple[str, str]] = []
    word_edits: list[tuple[int, int, str]] = []
    word_changes: list[tuple[str, str]] = []

    if spaced_runs:
        mw_lengths = index.multiword_lengths
        mw_min_words = mw_lengths[-1] if mw_lengths else 0
        mw_map = index.multiword_exact_map
        first_words = index.multiword_first_words
        run_analysis_cache: dict[
            str,
            tuple[
                list[tuple[int, int, str]],
                list[tuple[int, int, str, str | None]],
            ],
        ] = {}

        for origin, _run_end, run in spaced_runs:
            cached_run = run_analysis_cache.get(run)
            if cached_run is None:
                words = list(_ASCII_WORD_RE.finditer(run))
                num_words = len(words)
                rel_mw: list[tuple[int, int, str]] = []
                if mw_lengths and num_words >= mw_min_words:
                    wkeys = [w.group(0).lower().translate(_VARIANT_TRANS) for w in words]
                    i = 0
                    while i < num_words:
                        if wkeys[i] not in first_words:
                            i += 1
                            continue
                        matched = False
                        for k in mw_lengths:
                            if i + k > num_words:
                                continue
                            canonical = mw_map[k].get("".join(wkeys[i : i + k]))
                            if canonical is None:
                                continue
                            rel_mw.append((words[i].start(), words[i + k - 1].end(), canonical))
                            i += k
                            matched = True
                            break
                        if not matched:
                            i += 1

                rel_words: list[tuple[int, int, str, str | None]] = []
                for w in words:
                    w_str = w.group(0)
                    w_repl = memo.get(w_str, _MISSING)
                    if w_repl is _MISSING:
                        w_key = w_str.lower().translate(_VARIANT_TRANS)
                        w_canon = exact_map.get(w_key) if w_key else None
                        if w_canon is None and max_ascii_edits > 0:
                            w_canon = _match_fuzzy_general(index, w_key, max_ascii_edits)
                        memo[w_str] = w_canon
                        w_repl = w_canon
                    if w_repl is not None and w_repl != w_str:
                        rel_words.append((w.start(), w.end(), w_str, w_repl))  # type: ignore[arg-type]

                cached_run = (rel_mw, rel_words)
                run_analysis_cache[run] = cached_run

            rel_mw, rel_words = cached_run
            covered_mw: list[tuple[int, int]] = []
            if rel_mw:
                if spans_cache is None:
                    spans_cache = _protected_spans_with_starts(text)
                spans, starts = spans_cache
                for rs, re_, canonical in rel_mw:
                    abs_s = origin + rs
                    abs_e = origin + re_
                    if spans and _overlaps_sorted(abs_s, abs_e, spans, starts):
                        continue
                    covered_mw.append((rs, re_))
                    surface = run[rs:re_]
                    if surface != canonical:
                        mw_edits.append((abs_s, abs_e, canonical))
                        mw_changes.append((surface, canonical))

            if rel_words:
                if spans_cache is None:
                    spans_cache = _protected_spans_with_starts(text)
                spans, starts = spans_cache
                for ws, we, w_str, w_repl in rel_words:
                    if covered_mw and any(ws < ce and cs < we for cs, ce in covered_mw):
                        continue
                    abs_s = origin + ws
                    abs_e = origin + we
                    if spans and _overlaps_sorted(abs_s, abs_e, spans, starts):
                        continue
                    word_edits.append((abs_s, abs_e, w_repl))  # type: ignore[arg-type]
                    word_changes.append((w_str, w_repl))  # type: ignore[arg-type]

    if not whole_edits and not mw_edits and not word_edits:
        return text

    changes.extend(whole_changes)
    changes.extend(mw_changes)
    changes.extend(word_changes)
    all_edits = whole_edits + mw_edits + word_edits
    if len(all_edits) > 1 and (mw_edits or word_edits) and whole_edits:
        all_edits.sort()
    elif len(all_edits) > 1 and mw_edits and word_edits:
        all_edits.sort()

    out_parts: list[str] = []
    cursor = 0
    for start, end, canonical in all_edits:
        out_parts.append(text[cursor:start])
        out_parts.append(canonical)
        cursor = end
    out_parts.append(text[cursor:])
    return "".join(out_parts)


def _correct_ascii(
    text: str,
    ascii_terms: list[str],
    *,
    max_ascii_edits: int,
    changes: list[tuple[str, str]],
) -> str:
    if not ascii_terms:
        return text
    return _correct_ascii_indexed(
        text,
        _build_ascii_index(ascii_terms),
        max_ascii_edits=max_ascii_edits,
        changes=changes,
    )


_NEAR_PINYIN_MIN_LEN = 3
_NEAR_PINYIN_MAX_LEN = 6
_FUZZY_INITIALS = (("zh", "z"), ("ch", "c"), ("sh", "s"))
_FUZZY_FINALS = (("iang", "ian"), ("uang", "uan"), ("ang", "an"), ("eng", "en"), ("ing", "in"))
_CONFUSABLE_INITIAL_PAIRS = frozenset({
    ("l", "n"), ("n", "l"),
    ("l", "r"), ("r", "l"),
    ("l", "t"), ("t", "l"),
    ("f", "h"), ("h", "f"),
    ("z", "c"), ("c", "z"),
})


def _fuzzy_pinyin_bucket(syllable: str) -> str:
    s = syllable
    for src, dst in _FUZZY_INITIALS:
        if s.startswith(src):
            s = dst + s[len(src) :]
            break
    for src, dst in _FUZZY_FINALS:
        if s.endswith(src) and len(s) > len(src):
            s = s[: -len(src)] + dst
            break
    return s


def _syllables_near(a: str, b: str) -> bool:
    """Return True when two Mandarin syllables are acoustically confusable."""
    if a == b:
        return True
    fa, fb = _fuzzy_pinyin_bucket(a), _fuzzy_pinyin_bucket(b)
    if fa == fb:
        return True
    if len(a) >= 2 and len(b) >= 2:
        if (a[0], b[0]) in _CONFUSABLE_INITIAL_PAIRS and a[1:] == b[1:]:
            return True
        if _levenshtein_at_most(a, b, 1) <= 1 and (a[-1] == b[-1] or a[0] == b[0]):
            return True
    return False


class PinyinLexiconIndex:
    """Pre-indexed O(1) exact and optional 1-syllable near-homophone lookup."""

    def __init__(
        self,
        hotwords: list[str],
        *,
        frequencies: Mapping[str, int] | None = None,
        allow_near_pinyin: bool = False,
        meanings: Mapping[str, str] | None = None,
    ) -> None:
        self._freq = dict(frequencies or {})
        self._allow_near = bool(allow_near_pinyin)
        self._meanings = dict(meanings or {})
        self._order: dict[str, int] = {}
        self._by_exact: dict[tuple[str, ...], list[str]] = {}
        # (length, masked_pos, remaining_tuple) -> [(term, full_pinyin)]
        self._by_masked: dict[tuple[int, int, tuple[str, ...]], list[tuple[str, tuple[str, ...]]]] = {}
        self._by_fuzzy_exact: dict[tuple[str, ...], list[tuple[str, tuple[str, ...]]]] = {}
        # first syllable -> hotword lengths starting with it. Exact lookup can only hit
        # on such a syllable; near-pinyin lookup masks single syllables (incl. the first
        # one), so the prune in find_span is disabled when near matching is on.
        self._lengths_by_first: dict[str, list[int]] | None = {} if not allow_near_pinyin else None

        for raw in hotwords:
            term = str(raw).strip()
            if term in self._order or not _CJK_CHAR_RE.match(term):
                continue
            if not _CJK_MIN_LEN <= len(term) <= _CJK_MAX_LEN:
                continue
            pinyin = _pinyin_sequence(term)
            if not pinyin or len(pinyin) != len(term):
                continue
            self._order[term] = len(self._order)
            self._by_exact.setdefault(pinyin, []).append(term)
            if self._lengths_by_first is not None:
                self._lengths_by_first.setdefault(pinyin[0], []).append(len(term))
            if self._allow_near and _NEAR_PINYIN_MIN_LEN <= len(term) <= _NEAR_PINYIN_MAX_LEN:
                fuzzy_key = tuple(_fuzzy_pinyin_bucket(s) for s in pinyin)
                self._by_fuzzy_exact.setdefault(fuzzy_key, []).append((term, pinyin))
                n = len(pinyin)
                for pos in range(n):
                    masked = pinyin[:pos] + pinyin[pos + 1 :]
                    self._by_masked.setdefault((n, pos, masked), []).append((term, pinyin))

        self._lengths = sorted({len(term) for term in self._order}, reverse=True)
        if self._lengths_by_first is not None:
            self._lengths_by_first = {syllable: sorted(set(lengths), reverse=True) for syllable, lengths in self._lengths_by_first.items()}

    @property
    def empty(self) -> bool:
        return not self._by_exact

    def _scan_run(self, run: str) -> list[tuple[int, int, list[str], list[str]]]:
        """Candidate windows inside one CJK run as (offset, length, exact, near)."""
        run_pinyin = _pinyin_sequence_cached(run)
        if not run_pinyin or len(run_pinyin) != len(run):
            return []
        min_len = self._lengths[-1]
        lengths_by_first = self._lengths_by_first
        hits: list[tuple[int, int, list[str], list[str]]] = []
        for offset in range(len(run) - min_len + 1):
            lengths = self._lengths if lengths_by_first is None else lengths_by_first.get(run_pinyin[offset])
            if lengths is None:
                continue
            for length in lengths:
                if offset + length > len(run):
                    continue
                window = run[offset : offset + length]
                window_pinyin = run_pinyin[offset : offset + length]

                exact_pool = self._by_exact.get(window_pinyin) or []
                exact_cands = [t for t in exact_pool if t != window]
                near_cands: list[str] = []
                if self._allow_near and _NEAR_PINYIN_MIN_LEN <= length <= _NEAR_PINYIN_MAX_LEN:
                    seen_near = set(exact_cands) | {window}
                    # 1) Fuzzy-pinyin equivalent (e.g. zh/z, an/ang, en/eng, in/ing)
                    fuzzy_key = tuple(_fuzzy_pinyin_bucket(s) for s in window_pinyin)
                    for term, _tp in self._by_fuzzy_exact.get(fuzzy_key) or ():
                        if term not in seen_near:
                            seen_near.add(term)
                            near_cands.append(term)
                    # 2) Leave-one-syllable-out acoustically near syllable (e.g. ben-li-lun -> ben-ti-lun)
                    for pos in range(length):
                        masked = window_pinyin[:pos] + window_pinyin[pos + 1 :]
                        for term, tp in self._by_masked.get((length, pos, masked)) or ():
                            if term in seen_near:
                                continue
                            if _syllables_near(window_pinyin[pos], tp[pos]):
                                seen_near.add(term)
                                near_cands.append(term)

                if exact_cands or near_cands:
                    hits.append((offset, length, exact_cands, near_cands))
        return hits

    def find_span(
        self,
        text: str,
        *,
        is_eligible: Callable[[int, int], bool] | None = None,
    ) -> dict[str, object] | None:
        if not self._by_exact:
            return None
        min_len = self._lengths[-1]
        # A run's candidate windows do not depend on where the run sits, so scan each
        # distinct run once and only walk positions when some run has candidates.
        run_cache: dict[str, list[tuple[int, int, list[str], list[str]]]] = {}
        for run in set(_CJK_RUN_RE.findall(text)):
            if len(run) >= min_len:
                run_cache[run] = self._scan_run(run)
        if not any(run_cache.values()):
            return None

        protected: list[tuple[int, int]] | None = None
        starts: list[int] = []
        for match in _CJK_RUN_RE.finditer(text):
            run = match.group(0)
            hits = run_cache.get(run)
            if not hits:
                continue
            if protected is None:
                protected, starts = _protected_spans_with_starts(text)
            origin = match.start()
            for offset, length, exact_cands, near_cands in hits:
                start = origin + offset
                end = start + length
                if _overlaps_sorted(start, end, protected, starts):
                    continue
                if is_eligible is not None and not is_eligible(start, end):
                    continue
                exact_cands.sort(key=lambda term: (-int(self._freq.get(term, 0)), self._order[term]))
                near_cands.sort(key=lambda term: (-int(self._freq.get(term, 0)), self._order[term]))
                candidates = (exact_cands + near_cands)[:7]
                span: dict[str, object] = {
                    "start": start,
                    "end": end,
                    "surface": run[offset : offset + length],
                    "candidates": candidates,
                }
                if self._meanings:
                    span_meanings = {c: self._meanings[c] for c in candidates if self._meanings.get(c)}
                    if span_meanings:
                        span["meanings"] = span_meanings
                return span
        return None


@lru_cache(maxsize=32)
def _cached_pinyin_index(
    hotwords_key: tuple[str, ...],
    frequencies_key: tuple[tuple[str, int], ...],
    allow_near_pinyin: bool,
    meanings_key: tuple[tuple[str, str], ...],
) -> PinyinLexiconIndex:
    return PinyinLexiconIndex(
        list(hotwords_key),
        frequencies=dict(frequencies_key) if frequencies_key else None,
        allow_near_pinyin=allow_near_pinyin,
        meanings=dict(meanings_key) if meanings_key else None,
    )


def ambiguous_pinyin_span(
    text: str,
    hotwords: list[str],
    *,
    frequencies: dict[str, int] | None = None,
    is_eligible: Callable[[int, int], bool] | None = None,
    allow_near_pinyin: bool = False,
    meanings: Mapping[str, str] | None = None,
) -> dict[str, object] | None:
    """Return one ambiguous CJK span, or None.

    Toneless pinyin only ranks candidates. It never selects a replacement.
    Frequency is a sort key, not evidence that a candidate is correct.
    The leftmost unprotected window wins; longer hotwords win at that offset.
    """
    if not hotwords or not text:
        return None
    freq_key = tuple(sorted((str(k), int(v)) for k, v in frequencies.items())) if frequencies else ()
    meanings_key = tuple(sorted((str(k), str(v)) for k, v in meanings.items())) if meanings else ()
    index = _cached_pinyin_index(
        tuple(map(str, hotwords)),
        freq_key,
        bool(allow_near_pinyin),
        meanings_key,
    )
    return index.find_span(text, is_eligible=is_eligible)


_REPLACEMENT_RE = re.compile(r"^\s*(.+?)\s*(?:->|→|=>|＝>)\s*(.+?)\s*$")
_LEXICON_SPLIT_RE = re.compile(r"[,，、;；]+")


def _is_lexicon_term(token: str) -> bool:
    text = token.strip()
    if len(text) < _MIN_TERM_LEN or len(text) > _MAX_TERM_LEN:
        return False
    if text.isdigit():
        return False
    if any(ch in text for ch in "。！？\n"):
        return False
    if text.count(" ") >= 3:
        return False
    return True


def _looks_like_sentence(line: str) -> bool:
    if any(ch in line for ch in "。！？"):
        return True
    if _LEXICON_SPLIT_RE.search(line):
        return False
    cjk = sum(1 for ch in line if "\u4e00" <= ch <= "\u9fff")
    if cjk >= 12:
        return True
    if len(line) > 40:
        return True
    return False


def _parse_replacement_pair(raw: object) -> tuple[str, str] | None:
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        src = str(raw[0]).strip()
        dst = str(raw[1]).strip()
        if _is_lexicon_term(src) and _is_lexicon_term(dst) and src != dst:
            return src, dst
        return None
    match = _REPLACEMENT_RE.match(str(raw or ""))
    if match is None:
        return None
    src = match.group(1).strip()
    dst = match.group(2).strip()
    if _is_lexicon_term(src) and _is_lexicon_term(dst) and src != dst:
        return src, dst
    return None


def parse_user_lexicon(text: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Parse a user-facing lexicon blob into hotwords and explicit replacements.

    ``张征 → 张拯`` / ``CodeX -> Codex`` lines become replacements. Remaining
    comma/newline-separated short tokens become hotwords. Long prompt sentences
    are ignored so ASR context paragraphs do not pollute the correction list.
    """
    hotwords: list[str] = []
    replacements: list[tuple[str, str]] = []
    seen_hotwords: set[str] = set()
    seen_replacements: set[tuple[str, str]] = set()

    def _add_hotword(token: str) -> None:
        if token in seen_hotwords or not _is_lexicon_term(token):
            return
        seen_hotwords.add(token)
        hotwords.append(token)

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if _looks_like_sentence(line):
            continue
        parts = _LEXICON_SPLIT_RE.split(line) if _LEXICON_SPLIT_RE.search(line) else [line]
        for part in parts:
            token = part.strip()
            if not token:
                continue
            pair = _parse_replacement_pair(token)
            if pair is not None:
                if pair not in seen_replacements:
                    seen_replacements.add(pair)
                    replacements.append(pair)
                _add_hotword(pair[1])
                continue
            _add_hotword(token)
    return hotwords, replacements


def apply_lexicon_replacements(
    text: str,
    replacements: list[tuple[str, str]],
) -> tuple[str, list[tuple[str, str]]]:
    """Apply explicit ``src → dst`` substitutions, longest source first.

    This raw helper does not know about protected spans. ``correct_hotwords``
    is the entry that skips numbers, URLs, code, and negation.
    """
    if not text or not replacements:
        return text, []

    changes: list[tuple[str, str]] = []
    updated = text
    ordered = sorted(replacements, key=lambda pair: len(pair[0]), reverse=True)
    for src, dst in ordered:
        if not src or src == dst or src not in updated:
            continue
        if src.isascii():
            pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(src)}(?![A-Za-z0-9_])")

            def _literal_replacement(_match: re.Match[str], repl: str = dst) -> str:
                return repl

            next_text, count = pattern.subn(_literal_replacement, updated)
        else:
            count = updated.count(src)
            next_text = updated.replace(src, dst) if count else updated
        if count:
            updated = next_text
            changes.append((src, dst))
    return updated, changes


def _dst_safe_for_batch(src: str, dst: str) -> bool:
    """Return True when replacing all unblocked *src* occurrences with *dst* cannot affect later protected spans."""
    if not dst or any(ch in _BATCH_PROTECTED_DELIMS for ch in dst) or any(ch.isdigit() for ch in dst):
        return False
    # Adjacent replacement edges only affect mixed-script ASCII neighbors if dst alters ASCII boundary class.
    if _ascii_word_char(dst[0]) != _ascii_word_char(src[0]) or _ascii_word_char(dst[-1]) != _ascii_word_char(src[-1]):
        return False
    if any(ch in _BATCH_CJK_NUM_CHARS or ch in _BATCH_NEGATION_CHARS for ch in dst):
        return False
    return not dst.lower().startswith(("http", "www")) and not src.isspace()


def _token_safe_for_span_shift(token: str) -> bool:
    """Return True when *token* cannot create, destroy, or bridge protected spans."""
    if not token:
        return False
    for ch in token:
        if ch in _BATCH_SHIFT_UNSAFE_DELIMS or ch.isdigit() or ch in _BATCH_CJK_NUM_CHARS or ch in _BATCH_NEGATION_CHARS:
            return False
    return not token.lower().startswith(("http", "www"))


def _fast_ascii_lower(text: str) -> str:
    """Fast length-preserving lowercasing for offset-accurate substring search."""
    lowered = text.lower()
    if len(lowered) == len(text):
        return lowered
    return text.translate(_ASCII_LOWER_TRANS)


@lru_cache(maxsize=64)
def _compile_replacements(
    pairs_key: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str, bool, bool, str, bool, bool, str], ...]:
    ordered = sorted(pairs_key, key=lambda pair: len(pair[0]), reverse=True)
    out: list[tuple[str, str, bool, bool, str, bool, bool, str]] = []
    for src, dst in ordered:
        if not src or src == dst:
            continue
        ascii_src = src.isascii()
        casefold_ascii = ascii_src or any(("A" <= ch <= "Z") or ("a" <= ch <= "z") for ch in src)
        needle = _fast_ascii_lower(src) if casefold_ascii else src
        batch_ok = _dst_safe_for_batch(src, dst)
        shift_ok = batch_ok and _token_safe_for_span_shift(src) and _token_safe_for_span_shift(dst)
        out.append((src, dst, ascii_src, casefold_ascii, needle, batch_ok, shift_ok, _fast_ascii_lower(dst)))
    return tuple(out)


def _replace_outside_protected_with_cache(
    text: str,
    replacements: list[tuple[str, str]],
) -> tuple[str, list[tuple[str, str]], tuple[list[tuple[int, int]], list[int]] | None]:
    """Explicit replacements that skip protected spans, returning updated protected-span cache."""
    if not text or not replacements:
        return text, [], None
    changes: list[tuple[str, str]] = []
    updated = text
    try:
        compiled = _compile_replacements(tuple(replacements))
    except TypeError:
        compiled = _compile_replacements(tuple((str(s), str(d)) for s, d in replacements))
    lower_cache: str | None = None
    protected_cache: tuple[list[tuple[int, int]], list[int]] | None = None

    for src, dst, ascii_src, casefold_ascii, needle, batch_mode, shift_ok, dst_lower in compiled:
        if casefold_ascii:
            if lower_cache is None:
                lower_cache = _fast_ascii_lower(updated)
            haystack = lower_cache
        else:
            haystack = updated
        if needle not in haystack:
            continue

        use_batch = batch_mode and "@" not in updated
        can_shift = use_batch and shift_ok
        batch_edits: list[tuple[int, int]] = []
        search_from = 0
        src_first_word = src[0] in _ASCII_WORD_CHARS
        src_last_word = src[-1] in _ASCII_WORD_CHARS
        while True:
            index = haystack.find(needle, search_from)
            if index < 0:
                break
            end = index + len(src)
            actual = updated[index:end]
            if actual == dst:
                search_from = end
                continue
            if protected_cache is None:
                protected_cache = _protected_spans_with_starts(updated)
            spans, starts = protected_cache
            # Boundary and overlap tests are inlined: this loop runs per occurrence.
            slot = bisect_right(starts, end - 1) - 1
            blocked = slot >= 0 and spans[slot][1] > index
            if ascii_src:
                # _ascii_bounded, kept as two statements so both edges are always read.
                if index and updated[index - 1] in _ASCII_WORD_CHARS:
                    blocked = True
                if end != len(updated) and updated[end] in _ASCII_WORD_CHARS:
                    blocked = True
            # A mixed-script alias such as claw的c must not consume only the
            # first ASCII letter of claw的cli or claw的code.
            if src_first_word and index and updated[index - 1] in _ASCII_WORD_CHARS:
                blocked = True
            # Model names may carry a version immediately after the alias
            # (claw的opus5.5); only another ASCII letter or underscore means
            # this was a truncated word (claw的c within claw的cli).
            if not ascii_src and src_last_word and end < len(updated) and updated[end] in _ASCII_LETTER_OR_UNDERSCORE:
                blocked = True
            if blocked:
                search_from = index + 1
                continue
            if use_batch:
                if can_shift and end < len(updated) and ("://" in updated[end : end + 5] or "." in updated[end : end + 3]):
                    can_shift = False
                batch_edits.append((index, end))
                changes.append((actual, dst))
                search_from = end
            else:
                updated = updated[:index] + dst + updated[end:]
                changes.append((actual, dst))
                lower_cache = None
                protected_cache = None
                haystack = _fast_ascii_lower(updated) if casefold_ascii else updated
                search_from = index + len(dst)

        if batch_edits:
            parts: list[str] = []
            lower_parts: list[str] | None = [] if lower_cache is not None else None
            cur = 0
            for start, end in batch_edits:
                parts.append(updated[cur:start])
                parts.append(dst)
                if lower_parts is not None and lower_cache is not None:
                    lower_parts.append(lower_cache[cur:start])
                    lower_parts.append(dst_lower)
                cur = end
            parts.append(updated[cur:])
            updated = "".join(parts)
            if lower_parts is not None and lower_cache is not None:
                lower_parts.append(lower_cache[cur:])
                lower_cache = "".join(lower_parts)
            else:
                lower_cache = None
            if can_shift and protected_cache is not None:
                dst_len = len(dst)
                protected_cache = _shift_protected_spans(
                    protected_cache[0],
                    [(s, e, dst_len) for s, e in batch_edits],
                )
            else:
                protected_cache = None
    return updated, changes, protected_cache


def _replace_outside_protected(
    text: str,
    replacements: list[tuple[str, str]],
) -> tuple[str, list[tuple[str, str]]]:
    """Explicit replacements that skip protected spans. Longest source first."""
    updated, changes, _cache = _replace_outside_protected_with_cache(text, replacements)
    return updated, changes


def lexicon_from_args(args: object) -> tuple[list[str], list[tuple[str, str]]]:
    """Collect manual hotwords and replacements from CLI/config/常用词文本."""
    hotwords: list[str] = []
    replacements: list[tuple[str, str]] = []
    seen_hotwords: set[str] = set()
    seen_replacements: set[tuple[str, str]] = set()

    def _add_hotword(token: object) -> None:
        text = str(token).strip()
        if not text or text in seen_hotwords or not _is_lexicon_term(text):
            return
        seen_hotwords.add(text)
        hotwords.append(text)

    def _add_replacement(pair: tuple[str, str]) -> None:
        if pair in seen_replacements:
            return
        seen_replacements.add(pair)
        replacements.append(pair)
        _add_hotword(pair[1])

    for raw in getattr(args, "hotword", []) or []:
        _add_hotword(raw)

    context_hotwords, context_replacements = parse_user_lexicon(str(getattr(args, "asr_context", "") or ""))
    for token in context_hotwords:
        _add_hotword(token)
    for pair in context_replacements:
        _add_replacement(pair)

    for raw in getattr(args, "hotword_replacement", None) or getattr(args, "hotword_replacements", None) or []:
        replacement_pair = _parse_replacement_pair(raw)
        if replacement_pair is not None:
            _add_replacement(replacement_pair)

    return hotwords, replacements


def _active_asr_endpoint(args: object) -> tuple[str, str]:
    provider = str(getattr(args, "asr_provider", "qwen-asr") or "qwen-asr").strip().lower()
    if provider in {"confucius-asr", "openai-realtime"}:
        endpoint = str(getattr(args, "asr_realtime_endpoint", "") or "").strip()
    elif provider == "qwen-asr-service":
        endpoint = str(getattr(args, "qwen_service_endpoint", "") or "").strip()
    elif provider == "http-cloud":
        endpoint = str(getattr(args, "asr_endpoint", "") or "").strip()
    else:
        endpoint = ""
    return provider, endpoint


def lexicon_registry_from_args(args: object) -> Any | None:
    """Build or retrieve a LexiconRegistry when external lexicons are explicitly configured on *args*.

    Bare mock namespaces in unit tests that do not define ``enable_external_lexicons``
    return ``None`` so legacy tests stay isolated from user files on disk.
    """
    existing = getattr(args, "_lexicon_registry", None)
    if existing is not None:
        return existing
    if os.environ.get("RECORDIAN_DISABLE_EXTERNAL_LEXICONS", "").strip().lower() in {"1", "true", "yes"}:
        return None
    if not hasattr(args, "enable_external_lexicons"):
        return None
    if not bool(getattr(args, "enable_external_lexicons", False)):
        return None
    from .lexicon.overrides import DEFAULT_OVERRIDES_PATH
    from .lexicon.registry import DEFAULT_LEXICON_DIR, DEFAULT_TIER1_MAX_HOTWORDS, LexiconRegistry

    return LexiconRegistry(
        lexicon_dir=str(getattr(args, "lexicon_dir", DEFAULT_LEXICON_DIR) or DEFAULT_LEXICON_DIR),
        overrides_path=str(getattr(args, "lexicon_overrides", DEFAULT_OVERRIDES_PATH) or DEFAULT_OVERRIDES_PATH),
        context_rules=getattr(args, "lexicon_context_rules", ()) or (),
        tier1_max_hotwords=int(getattr(args, "lexicon_tier1_max", DEFAULT_TIER1_MAX_HOTWORDS)),
        enabled=True,
    )


def _auto_hotwords_tail(auto_lexicon: object | None, manual_hotwords: list[str]) -> list[str]:
    compose = getattr(auto_lexicon, "compose_hotwords", None)
    if not callable(compose):
        return []
    try:
        composed = list(compose(manual_hotwords))
    except Exception:
        return []
    manual_lower = {m.lower() for m in manual_hotwords}
    return [t for t in composed if t.lower() not in manual_lower]


def compose_effective_hotwords(
    args: object,
    auto_lexicon: object | None = None,
    *,
    lexicon_registry: Any | None = None,
) -> list[str]:
    hotwords, replacements = lexicon_from_args(args)
    registry = lexicon_registry if lexicon_registry is not None else lexicon_registry_from_args(args)
    if registry is not None:
        try:
            provider, endpoint = _active_asr_endpoint(args)
            auto_tail = _auto_hotwords_tail(auto_lexicon, hotwords)
            selected = registry.select_tier1_hotwords(
                manual_hotwords=hotwords,
                manual_replacements=replacements,
                manual_aliases=getattr(args, "contextual_aliases", ()) or (),
                auto_hotwords=auto_tail,
                provider=provider,
                endpoint=endpoint,
                explicit_max_classification=str(getattr(args, "lexicon_max_classification", "") or "") or None,
            )
            if selected:
                return list(selected)
        except Exception:
            pass
    compose = getattr(auto_lexicon, "compose_hotwords", None)
    if callable(compose):
        try:
            return list(compose(hotwords))
        except Exception:
            return hotwords
    return hotwords


def resolve_tier2_lexicon(
    args: object,
    auto_lexicon: object | None = None,
    *,
    lexicon_registry: Any | None = None,
) -> Any | None:
    """Resolve the untruncated Tier-2 correction bundle if external lexicons are active."""
    registry = lexicon_registry if lexicon_registry is not None else lexicon_registry_from_args(args)
    if registry is None:
        return None
    hotwords, replacements = lexicon_from_args(args)
    auto_tail = _auto_hotwords_tail(auto_lexicon, hotwords)
    corr_provider = str(getattr(args, "correction_provider", "jev") or "jev").strip().lower()
    corr_endpoint = str(getattr(args, "semif_endpoint", "") or "").strip()
    try:
        return registry.build_tier2_bundle(
            manual_hotwords=hotwords,
            manual_replacements=replacements,
            manual_aliases=getattr(args, "contextual_aliases", ()) or (),
            auto_hotwords=auto_tail,
            provider=corr_provider,
            endpoint=corr_endpoint,
            explicit_max_classification=str(getattr(args, "lexicon_max_classification", "") or "") or None,
        )
    except Exception:
        return None


def correct_hotwords(
    text: str,
    hotwords: list[str],
    *,
    max_ascii_edits: int = 1,
    replacements: list[tuple[str, str]] | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    """Rewrite near-miss variants of hotwords in *text* to their canonical form.

    Returns ``(corrected_text, changes)`` where *changes* is a list of
    ``(original, replacement)`` pairs in the order they were applied.
    Explicit replacements run first. ASCII case, spacing, and limited
    edit-distance still apply. Toneless CJK pinyin never rewrites text;
    use :func:`ambiguous_pinyin_span` when a later judge needs candidates.
    Numbers, URLs, code, and the token after a negation are left unchanged.
    """
    if not text.strip():
        return text, []

    changes: list[tuple[str, str]] = []
    corrected = text
    protected_cache: tuple[list[tuple[int, int]], list[int]] | None = None
    if replacements:
        corrected, replacement_changes, protected_cache = _replace_outside_protected_with_cache(corrected, replacements)
        changes.extend(replacement_changes)

    if not hotwords:
        return corrected, changes

    index = _compile_hotword_index(tuple(map(str, hotwords)))
    corrected = _correct_ascii_indexed(
        corrected,
        index,
        max_ascii_edits=max_ascii_edits,
        changes=changes,
        protected_cache=protected_cache,
    )
    return corrected, changes
