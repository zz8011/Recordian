"""LexiconSnapshot v1 schema and normalized data types.

Standard-library only. External lexicon sources (knowledge graphs, glossaries,
project symbol indices, team directories) emit JSON documents conforming to
``schema_version == 1`` so Recordian remains decoupled from any specific upstream.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = 1

VALID_KINDS: frozenset[str] = frozenset({"person", "org", "project", "repo", "infra", "tool", "term"})
VALID_HEARD_MODES: frozenset[str] = frozenset({"exact", "contextual"})
CLASSIFICATION_RANK: dict[str, int] = {
    "public": 0,
    "internal": 1,
    "confidential": 2,
    "owner_only": 3,
}


def classification_rank(value: str | None) -> int:
    """Return numeric rank; unknown classifications fail closed to the strictest tier."""
    if not isinstance(value, str):
        return len(CLASSIFICATION_RANK)
    return CLASSIFICATION_RANK.get(value.strip().lower(), len(CLASSIFICATION_RANK))


def max_classification(a: str, b: str) -> str:
    return a if classification_rank(a) >= classification_rank(b) else b


@dataclass(frozen=True, slots=True)
class HeardAsRule:
    """A known ASR mishearing for a canonical lexicon term."""

    heard: str
    mode: str = "contextual"  # "exact" | "contextual"


@dataclass(frozen=True, slots=True)
class LexiconEntry:
    """One normalized vocabulary entry from any lexicon source."""

    term: str
    kind: str = "term"
    scopes: tuple[str, ...] = ()
    classification: str = "internal"
    priority: int = 75
    aliases: tuple[str, ...] = ()
    heard_as: tuple[HeardAsRule, ...] = ()
    meaning: str = ""
    active: bool = True
    updated_at: str = ""
    source: str = ""


@dataclass(frozen=True, slots=True)
class LexiconSnapshot:
    """Parsed external lexicon file (LexiconSnapshot v1)."""

    schema_version: int
    source: str
    generated_at: str
    entries: tuple[LexiconEntry, ...]
    path: str = ""


@dataclass(frozen=True, slots=True)
class TypedContextualAlias:
    """Typed heard->word contextual disambiguation entry for Jev / SemIf."""

    heard: str
    word: str
    kind: str = "tool"
    meaning: str = ""
    scopes: tuple[str, ...] = ()
    classification: str = "internal"

    def to_legacy_dict(self) -> dict[str, str]:
        return {
            "heard": self.heard,
            "word": self.word,
            "meaning": self.meaning,
            "kind": self.kind,
        }


def parse_heard_as(raw_items: Any) -> tuple[HeardAsRule, ...]:
    rules: list[HeardAsRule] = []
    seen: set[tuple[str, str]] = set()
    if not isinstance(raw_items, list):
        return ()
    for item in raw_items:
        if isinstance(item, str):
            heard, mode = item.strip(), "contextual"
        elif isinstance(item, Mapping):
            heard = str(item.get("heard") or "").strip()
            mode = str(item.get("mode") or "contextual").strip().lower()
        else:
            continue
        if not heard or mode not in VALID_HEARD_MODES:
            continue
        key = (heard.lower(), mode)
        if key in seen:
            continue
        seen.add(key)
        rules.append(HeardAsRule(heard=heard, mode=mode))
    return tuple(rules)


def parse_entry_dict(raw: Mapping[str, Any], *, default_source: str = "") -> LexiconEntry | None:
    """Parse one raw entry dict; returns None if term is missing or invalid."""
    term = str(raw.get("term") or "").strip()
    if not term or len(term) < 2 or len(term) > 48:
        return None
    kind = str(raw.get("kind") or "term").strip().lower()
    if kind not in VALID_KINDS:
        kind = "term"
    cls = str(raw.get("classification") or "internal").strip().lower()
    if cls not in CLASSIFICATION_RANK:
        # Unknown classification fails closed to strictest level.
        cls = "owner_only"
    try:
        priority = max(0, min(100, int(raw.get("priority", 75))))
    except (TypeError, ValueError):
        priority = 75
    raw_scopes = raw.get("scopes") or ()
    scopes = tuple(
        sorted({str(s).strip() for s in raw_scopes if isinstance(s, str) and s.strip()})
        if isinstance(raw_scopes, (list, tuple))
        else ()
    )
    raw_aliases = raw.get("aliases") or ()
    aliases = tuple(
        sorted(
            {
                str(a).strip()
                for a in raw_aliases
                if isinstance(a, str) and a.strip() and str(a).strip().lower() != term.lower()
            }
        )
        if isinstance(raw_aliases, (list, tuple))
        else ()
    )
    heard_as = parse_heard_as(raw.get("heard_as"))
    meaning = " ".join(str(raw.get("meaning") or "").split()).strip()
    active = bool(raw.get("active", True))
    updated_at = str(raw.get("updated_at") or "").strip()
    source = str(raw.get("source") or default_source).strip()
    return LexiconEntry(
        term=term,
        kind=kind,
        scopes=scopes,
        classification=cls,
        priority=priority,
        aliases=aliases,
        heard_as=heard_as,
        meaning=meaning,
        active=active,
        updated_at=updated_at,
        source=source,
    )


def parse_snapshot_dict(data: Any, *, path: str = "") -> LexiconSnapshot:
    """Validate and parse a LexiconSnapshot v1 payload."""
    if not isinstance(data, Mapping):
        raise ValueError("lexicon snapshot must be a JSON object")
    version = data.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(f"unsupported lexicon schema_version: {version!r} (expected {SCHEMA_VERSION})")
    source = str(data.get("source") or "external").strip() or "external"
    generated_at = str(data.get("generated_at") or "").strip()
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise ValueError("lexicon snapshot 'entries' must be a list")
    entries: list[LexiconEntry] = []
    for item in raw_entries:
        if not isinstance(item, Mapping):
            continue
        parsed = parse_entry_dict(item, default_source=source)
        if parsed is not None:
            entries.append(parsed)
    return LexiconSnapshot(
        schema_version=SCHEMA_VERSION,
        source=source,
        generated_at=generated_at,
        entries=tuple(entries),
        path=path,
    )
