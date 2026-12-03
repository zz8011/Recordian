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
from collections.abc import Callable, Mapping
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
_CODE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\([^)\n]*\)|\b[A-Za-z]+_[A-Za-z0-9_]+\b")
_LATIN_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
_CJK_NUM_RE = re.compile(r"[零〇一二两三四五六七八九十百千万亿]{2,}")
_NEGATION_RE = re.compile(
    r"(?:不要|不是|没有|不可以|不会|不能|并未|并不|别|不|没)\s*"
    r"([A-Za-z][A-Za-z0-9]*(?:[ ._-][A-Za-z0-9]+)*|[一-鿿]{1,8})"
)


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < stop and begin < end for begin, stop in spans)


def _protected_spans(text: str) -> list[tuple[int, int]]:
    """Ranges that deterministic replacement and pinyin candidates must not touch."""
    spans: list[tuple[int, int]] = []
    for pattern in (_FENCE_RE, _BACKTICK_RE, _URL_RE, _EMAIL_RE, _CODE_RE, _LATIN_NUM_RE, _CJK_NUM_RE):
        spans.extend((match.start(), match.end()) for match in pattern.finditer(text))
    spans.extend((match.start(1), match.end(1)) for match in _NEGATION_RE.finditer(text))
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
    return re.sub(r"[\s._-]+", "", str(token).casefold())


def _hotword_preference_rank(token: str) -> tuple[int, int, str]:
    text = str(token)
    compact = re.sub(r"[\s._-]+", "", text)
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


def _pinyin_sequence(text: str) -> tuple[str, ...] | None:
    """Return lowercase pinyin syllables for a CJK string, None if unavailable."""
    try:
        from pypinyin import Style, lazy_pinyin
    except ModuleNotFoundError:
        return None
    try:
        return tuple(syllable.lower() for syllable in lazy_pinyin(text, style=Style.NORMAL, errors="ignore"))
    except Exception:
        return None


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


def _correct_ascii_pass(
    text: str,
    targets: list[tuple[str, str]],
    pattern: re.Pattern[str],
    *,
    max_ascii_edits: int,
    changes: list[tuple[str, str]],
) -> str:
    replacements: list[tuple[int, int, str]] = []
    protected = _protected_spans(text)
    for match in pattern.finditer(text):
        if _overlaps(match.start(), match.end(), protected):
            continue
        candidate = match.group(0)
        candidate_key = _hotword_variant_key(candidate)
        if not candidate_key:
            continue
        # Exact match (surface or case/separator variant) takes precedence over fuzzy.
        exact_matched = False
        for target_key, canonical in targets:
            if candidate == canonical:
                exact_matched = True
                break
            if candidate_key == target_key:
                # Case / spacing / separator variant of a known hotword.
                replacements.append((match.start(), match.end(), canonical))
                changes.append((candidate, canonical))
                exact_matched = True
                break
        if exact_matched:
            continue

        if max_ascii_edits > 0:
            for target_key, canonical in targets:
                allowed = _allowed_ascii_edits(target_key, max_ascii_edits)
                if allowed and _levenshtein_at_most(candidate_key, target_key, allowed) <= allowed:
                    replacements.append((match.start(), match.end(), canonical))
                    changes.append((candidate, canonical))
                    break

    for start, end, canonical in reversed(replacements):
        text = text[:start] + canonical + text[end:]
    return text


def _correct_ascii(
    text: str,
    ascii_terms: list[str],
    *,
    max_ascii_edits: int,
    changes: list[tuple[str, str]],
) -> str:
    if not ascii_terms:
        return text

    targets = [(_hotword_variant_key(term), term) for term in ascii_terms]
    # Phrase pass first so multiword hotwords win as a whole; the word pass
    # then recovers variants inside runs the phrase pass left untouched.
    # Already-canonical words hit the ``candidate == canonical`` break, so
    # the second pass neither re-replaces nor double-records.
    text = _correct_ascii_pass(text, targets, _ASCII_RUN_RE, max_ascii_edits=max_ascii_edits, changes=changes)
    text = _correct_ascii_pass(text, targets, _ASCII_WORD_RE, max_ascii_edits=max_ascii_edits, changes=changes)
    return text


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
            if self._allow_near and _NEAR_PINYIN_MIN_LEN <= len(term) <= _NEAR_PINYIN_MAX_LEN:
                fuzzy_key = tuple(_fuzzy_pinyin_bucket(s) for s in pinyin)
                self._by_fuzzy_exact.setdefault(fuzzy_key, []).append((term, pinyin))
                n = len(pinyin)
                for pos in range(n):
                    masked = pinyin[:pos] + pinyin[pos + 1 :]
                    self._by_masked.setdefault((n, pos, masked), []).append((term, pinyin))

        self._lengths = sorted({len(term) for term in self._order}, reverse=True)

    @property
    def empty(self) -> bool:
        return not self._by_exact

    def find_span(
        self,
        text: str,
        *,
        is_eligible: Callable[[int, int], bool] | None = None,
    ) -> dict[str, object] | None:
        if not self._by_exact:
            return None
        protected = _protected_spans(text)
        for match in _CJK_RUN_RE.finditer(text):
            run = match.group(0)
            origin = match.start()
            run_pinyin = _pinyin_sequence(run)
            if not run_pinyin or len(run_pinyin) != len(run):
                continue
            for offset in range(len(run)):
                for length in self._lengths:
                    if offset + length > len(run):
                        continue
                    start = origin + offset
                    end = start + length
                    if _overlaps(start, end, protected):
                        continue
                    window = text[start:end]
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

                    if not exact_cands and not near_cands:
                        continue
                    if is_eligible is not None and not is_eligible(start, end):
                        continue
                    exact_cands.sort(key=lambda term: (-int(self._freq.get(term, 0)), self._order[term]))
                    near_cands.sort(key=lambda term: (-int(self._freq.get(term, 0)), self._order[term]))
                    candidates = (exact_cands + near_cands)[:7]
                    span: dict[str, object] = {
                        "start": start,
                        "end": end,
                        "surface": window,
                        "candidates": candidates,
                    }
                    if self._meanings:
                        span_meanings = {c: self._meanings[c] for c in candidates if self._meanings.get(c)}
                        if span_meanings:
                            span["meanings"] = span_meanings
                    return span
        return None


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
    index = PinyinLexiconIndex(
        hotwords,
        frequencies=frequencies,
        allow_near_pinyin=allow_near_pinyin,
        meanings=meanings,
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
            pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(src)}(?![A-Za-z0-9])")
            next_text, count = pattern.subn(dst, updated)
        else:
            count = updated.count(src)
            next_text = updated.replace(src, dst) if count else updated
        if count:
            updated = next_text
            changes.append((src, dst))
    return updated, changes


def _replace_outside_protected(
    text: str,
    replacements: list[tuple[str, str]],
) -> tuple[str, list[tuple[str, str]]]:
    """Explicit replacements that skip protected spans. Longest source first."""
    if not text or not replacements:
        return text, []
    changes: list[tuple[str, str]] = []
    updated = text
    ordered = sorted(replacements, key=lambda pair: len(pair[0]), reverse=True)
    for src, dst in ordered:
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
            blocked = _overlaps(index, end, _protected_spans(updated))
            if ascii_src and not _ascii_bounded(updated, index, end):
                blocked = True
            # A mixed-script alias such as claw的c must not consume only the
            # first ASCII letter of claw的cli or claw的code.
            if _ascii_word_char(src[0]) and index > 0 and _ascii_word_char(updated[index - 1]):
                blocked = True
            # Model names may carry a version immediately after the alias
            # (claw的opus5.5); only another ASCII letter or underscore means
            # this was a truncated word (claw的c within claw的cli).
            if (
                not ascii_src
                and _ascii_word_char(src[-1])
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
    if provider == "confucius-asr":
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
    if replacements:
        corrected, replacement_changes = _replace_outside_protected(corrected, replacements)
        changes.extend(replacement_changes)

    if not hotwords:
        return corrected, changes

    ascii_terms, _cjk_terms = _canonical_hotwords(hotwords)
    corrected = _correct_ascii(corrected, ascii_terms, max_ascii_edits=max_ascii_edits, changes=changes)
    return corrected, changes
