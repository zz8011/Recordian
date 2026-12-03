"""Bounded context and declared options for one lexicon-supported word."""

from __future__ import annotations

from typing import Any

from .contextual_choice import CandidateEdit, Choice

# Preserve the existing vocabulary policy. It is calibrated separately from
# particles; unifying the executor must not silently retune either adapter.
MIN_TOP = 0.70
MIN_MARGIN = 0.20
CONTEXT_FLANK = 160
PREVIOUS_LIMIT = 256
MAX_OPTIONS = 8
_INSTRUCTIONS = "这是整句识别假设。只能选择一个候选条件。不要改条件以外的字，不要删字。"


def vocabulary_choice(
    text: str,
    span: dict[str, Any],
    *,
    context: str = "",
) -> tuple[str, Choice] | None:
    """Build one bounded choice while keeping offsets in the full snapshot."""
    start, end = span.get("start"), span.get("end")
    surface = span.get("surface")
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start < end <= len(text)
        or not isinstance(surface, str)
        or text[start:end] != surface
    ):
        return None
    begin, stop = max(0, start - CONTEXT_FLANK), min(len(text), end + CONTEXT_FLANK)
    before, after = text[begin:start], text[end:stop]
    focus = before + surface + after
    state = focus + f"\n只判断这个跨度：「{surface}」"
    if context:
        state = f"上一段：{context[-PREVIOUS_LIMIT:]}\n{state}"
    options = {"keep": f"原句中的{surface}在此语境正确，保持原文。{focus}"}
    edits: dict[str, tuple[CandidateEdit, ...]] = {"keep": ()}
    meanings = span.get("meanings")
    meaning_map = meanings if isinstance(meanings, dict) else {}
    seen = {surface}
    for candidate in span.get("candidates", []):
        if not isinstance(candidate, str) or not candidate or len(candidate) > 32 or candidate in seen:
            continue
        seen.add(candidate)
        key = f"c{len(options) - 1}"
        desc = str(meaning_map.get(candidate) or "").strip()
        label = f"{candidate}（{desc}）" if desc else candidate
        options[key] = (
            f"此语境应该使用{label}，应把{surface}替换为{candidate}，其余不变。" + before + candidate + after
        )
        edits[key] = (CandidateEdit(start, end, surface, candidate),)
        if len(options) >= MAX_OPTIONS:
            break
    if len(options) == 1:
        return None
    return state, Choice(
        "pick",
        {"type": "choice", "instructions": _INSTRUCTIONS, "criteria": options},
        edits,
    )


def typed_alias_choice(
    text: str,
    item: dict[str, Any],
    *,
    context: str = "",
) -> tuple[str, Choice] | None:
    """Build one bounded replacement choice for a typed contextual alias (person/org/project/tool/term)."""
    start, end = item.get("start"), item.get("end")
    surface = item.get("surface")
    word = item.get("word")
    meaning = str(item.get("meaning") or "").strip()
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start < end <= len(text)
        or not isinstance(surface, str)
        or not isinstance(word, str)
        or not word
        or text[start:end] != surface
        or word == surface
    ):
        return None
    begin, stop = max(0, start - CONTEXT_FLANK), min(len(text), end + CONTEXT_FLANK)
    before, after = text[begin:start], text[end:stop]
    focus = before + surface + after
    state = focus + f"\n只判断这个跨度：「{surface}」"
    if context:
        state = f"上一段：{context[-PREVIOUS_LIMIT:]}\n{state}"
    desc = f"{word}（{meaning}）" if meaning else word
    instructions = (
        f"这是整句语音识别假设。用户的个人与公司常用词里，{desc} 经常被语音识别误听成「{surface}」。"
        "请只根据语境判断应该保持原词还是替换为该常用词；不确定时必须选择保持原文。不要改动跨度以外的字。"
    )
    options = {
        "keep": f"原句中的「{surface}」在此语境意思通顺正确，保持原文。{focus}",
        "replace": f"原句这里实际说的是常用词「{desc}」，应把「{surface}」替换为「{word}」，其余不变。"
        + before
        + word
        + after,
    }
    edits: dict[str, tuple[CandidateEdit, ...]] = {
        "keep": (),
        "replace": (CandidateEdit(start, end, surface, word),),
    }
    return state, Choice(
        "alias",
        {"type": "choice", "instructions": instructions, "criteria": options},
        edits,
    )
