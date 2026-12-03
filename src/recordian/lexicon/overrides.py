"""Persistent user lexicon overrides (highest precedence, never overwritten by syncs).

Stored at ``~/.config/recordian/user_lexicon_overrides.json`` with ``0600``
permissions via atomic temp-file replacement.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .schema import HeardAsRule, LexiconEntry, parse_entry_dict

DEFAULT_OVERRIDES_PATH = "~/.config/recordian/user_lexicon_overrides.json"


@dataclass(slots=True)
class UserLexiconOverrides:
    """User-owned manual additions, mishearing fixes, and noise blocklist."""

    additions: list[LexiconEntry] = field(default_factory=list)
    replacements: list[dict[str, str]] = field(default_factory=list)
    blocklist: set[str] = field(default_factory=set)

    @property
    def blocklist_lower(self) -> set[str]:
        return {b.strip().lower() for b in self.blocklist if b and b.strip()}


def load_overrides(path: Path | str = DEFAULT_OVERRIDES_PATH) -> UserLexiconOverrides:
    target = Path(path).expanduser()
    if not target.exists():
        return UserLexiconOverrides()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return UserLexiconOverrides()
    if not isinstance(data, dict):
        return UserLexiconOverrides()

    additions: list[LexiconEntry] = []
    for raw in data.get("additions") or []:
        if isinstance(raw, dict):
            parsed = parse_entry_dict(raw, default_source="user_override")
            if parsed is not None:
                additions.append(parsed)

    replacements: list[dict[str, str]] = []
    seen_rep: set[tuple[str, str, str]] = set()
    for raw in data.get("replacements") or []:
        if not isinstance(raw, dict):
            continue
        src = str(raw.get("src") or "").strip()
        dst = str(raw.get("dst") or "").strip()
        mode = str(raw.get("mode") or "exact").strip().lower()
        if mode not in {"exact", "contextual"}:
            mode = "exact"
        meaning = " ".join(str(raw.get("meaning") or "").split()).strip()
        kind = str(raw.get("kind") or "term").strip().lower()
        if not src or not dst or src == dst:
            continue
        key = (src.lower(), dst.lower(), mode)
        if key in seen_rep:
            continue
        seen_rep.add(key)
        replacements.append({"src": src, "dst": dst, "mode": mode, "meaning": meaning, "kind": kind})

    blocklist = {str(b).strip() for b in (data.get("blocklist") or []) if isinstance(b, str) and b.strip()}
    return UserLexiconOverrides(additions=additions, replacements=replacements, blocklist=blocklist)


def _entry_to_dict(entry: LexiconEntry) -> dict[str, Any]:
    out: dict[str, Any] = {
        "term": entry.term,
        "kind": entry.kind,
        "scopes": list(entry.scopes),
        "classification": entry.classification,
        "priority": entry.priority,
        "active": entry.active,
    }
    if entry.aliases:
        out["aliases"] = list(entry.aliases)
    if entry.heard_as:
        out["heard_as"] = [{"heard": h.heard, "mode": h.mode} for h in entry.heard_as]
    if entry.meaning:
        out["meaning"] = entry.meaning
    if entry.updated_at:
        out["updated_at"] = entry.updated_at
    return out


def save_overrides(overrides: UserLexiconOverrides, path: Path | str = DEFAULT_OVERRIDES_PATH) -> Path:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "additions": [_entry_to_dict(e) for e in overrides.additions],
        "replacements": list(overrides.replacements),
        "blocklist": sorted(overrides.blocklist, key=str.lower),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def add_override_term(
    path: Path | str,
    *,
    term: str,
    kind: str = "term",
    meaning: str = "",
    scopes: list[str] | None = None,
    priority: int = 98,
    classification: str = "internal",
    heard_as: list[HeardAsRule] | None = None,
) -> Path:
    ov = load_overrides(path)
    clean = term.strip()
    if not clean:
        raise ValueError("term must not be empty")
    ov.blocklist = {b for b in ov.blocklist if b.lower() != clean.lower()}
    ov.additions = [e for e in ov.additions if e.term.lower() != clean.lower()]
    ov.additions.append(
        LexiconEntry(
            term=clean,
            kind=kind,
            scopes=tuple(sorted({s.strip() for s in (scopes or []) if s.strip()})),
            classification=classification,
            priority=max(0, min(100, int(priority))),
            heard_as=tuple(heard_as or ()),
            meaning=meaning.strip(),
            active=True,
            source="user_override",
        )
    )
    return save_overrides(ov, path)


def add_override_fix(
    path: Path | str,
    *,
    src: str,
    dst: str,
    mode: str = "exact",
    meaning: str = "",
    kind: str = "term",
) -> Path:
    ov = load_overrides(path)
    s_clean, d_clean = src.strip(), dst.strip()
    if not s_clean or not d_clean or s_clean == d_clean:
        raise ValueError("src and dst must be non-empty and distinct")
    mode_clean = "contextual" if mode == "contextual" else "exact"
    ov.blocklist = {b for b in ov.blocklist if b.lower() != d_clean.lower()}
    ov.replacements = [
        r for r in ov.replacements if not (r["src"].lower() == s_clean.lower() and r["dst"].lower() == d_clean.lower())
    ]
    ov.replacements.append(
        {"src": s_clean, "dst": d_clean, "mode": mode_clean, "meaning": meaning.strip(), "kind": kind}
    )
    return save_overrides(ov, path)


def add_blocklist_term(path: Path | str, term: str) -> Path:
    ov = load_overrides(path)
    clean = term.strip()
    if not clean:
        raise ValueError("term must not be empty")
    ov.blocklist.add(clean)
    ov.additions = [e for e in ov.additions if e.term.lower() != clean.lower()]
    return save_overrides(ov, path)


def remove_blocklist_term(path: Path | str, term: str) -> Path:
    ov = load_overrides(path)
    clean = term.strip().lower()
    ov.blocklist = {b for b in ov.blocklist if b.lower() != clean}
    return save_overrides(ov, path)
