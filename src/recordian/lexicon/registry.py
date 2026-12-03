"""Two-tier hot-reloading LexiconRegistry.

Merges layered sources with deterministic precedence:
    blocklist > user overrides & manual config > external LexiconSnapshot v1 files > auto_lexicon

Produces two distinct views per dictation turn:
  - Tier 1 (Hot Set): top-K dynamically ranked terms for ASR ``system_prompt``,
    weighted by base priority, active desktop window scope hints, 30-min session
    recency, and recent Tier-2 correction feedback.
  - Tier 2 (Full Correction Bundle): up to 2,000+ structured entries (no 64-term
    truncation), exact replacements, typed contextual aliases, and per-term
    metadata (kind + meaning) for O(1) indexed correction + Jev disambiguation.

Both views pass through the mechanical outbound privacy gate before leaving the
registry.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .context import DesktopContext, DesktopContextCache, match_scope_hints, scope_match_strength
from .overrides import DEFAULT_OVERRIDES_PATH, UserLexiconOverrides, load_overrides
from .privacy import filter_entries_for_endpoint
from .schema import (
    HeardAsRule,
    LexiconEntry,
    LexiconSnapshot,
    TypedContextualAlias,
    max_classification,
    parse_snapshot_dict,
)

logger = logging.getLogger(__name__)

DEFAULT_LEXICON_DIR = "~/.local/share/recordian/lexicons"
DEFAULT_TIER1_MAX_HOTWORDS = 24
DEFAULT_TIER2_MAX_TERMS = 2000
RECENCY_WINDOW_S = 1800.0  # 30 minutes


@dataclass(frozen=True, slots=True)
class Tier2Lexicon:
    """Full structured lexicon handed to deterministic + contextual correctors."""

    terms: tuple[str, ...]
    exact_replacements: tuple[tuple[str, str], ...]
    contextual_aliases: tuple[TypedContextualAlias, ...]
    entries_by_term: dict[str, LexiconEntry]

    def legacy_hotword_list(self) -> list[str]:
        """Flat list compatible with legacy ``hotwords`` callers (replacements + terms)."""
        out = [f"{src}→{dst}" for src, dst in self.exact_replacements]
        out.extend(self.terms)
        return out


@dataclass(slots=True)
class _CachedFile:
    mtime_ns: int
    size: int
    snapshot: LexiconSnapshot


class LexiconRegistry:
    """Thread-safe, mtime hot-reloading registry over external snapshots and overrides."""

    def __init__(
        self,
        *,
        lexicon_dir: Path | str = DEFAULT_LEXICON_DIR,
        overrides_path: Path | str = DEFAULT_OVERRIDES_PATH,
        context_cache: DesktopContextCache | None = None,
        context_rules: Sequence[dict[str, Any]] = (),
        tier1_max_hotwords: int = DEFAULT_TIER1_MAX_HOTWORDS,
        tier2_max_terms: int = DEFAULT_TIER2_MAX_TERMS,
        enabled: bool = True,
    ) -> None:
        self.lexicon_dir = Path(lexicon_dir).expanduser()
        self.overrides_path = Path(overrides_path).expanduser()
        self._context_cache = context_cache or DesktopContextCache()
        self._context_rules = tuple(context_rules)
        self.tier1_max_hotwords = max(0, int(tier1_max_hotwords))
        self.tier2_max_terms = max(64, int(tier2_max_terms))
        self.enabled = bool(enabled)

        self._lock = threading.RLock()
        self._file_cache: dict[Path, _CachedFile] = {}
        self._warned_bad_files: dict[Path, tuple[int, int]] = {}
        self._overrides_sig: tuple[int, int] | None = None
        self._overrides = UserLexiconOverrides()

        # In-memory session recency and correction feedback (monotonic timestamps)
        self._recent_terms: dict[str, float] = {}
        self._recent_scopes: dict[str, float] = {}
        self._recent_corrections: dict[str, float] = {}

    # ------------------------------------------------------------ hot reload
    def _refresh_locked(self) -> None:
        self._refresh_overrides_locked()
        if not self.enabled:
            return
        if not self.lexicon_dir.is_dir():
            self._file_cache.clear()
            return
        present: set[Path] = set()
        for path in sorted(self.lexicon_dir.glob("*.json")):
            if path.name.startswith("."):
                continue
            present.add(path)
            try:
                st = path.stat()
            except OSError:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            cached = self._file_cache.get(path)
            if cached is not None and (cached.mtime_ns, cached.size) == sig:
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                snap = parse_snapshot_dict(raw, path=str(path))
                self._file_cache[path] = _CachedFile(mtime_ns=st.st_mtime_ns, size=st.st_size, snapshot=snap)
                self._warned_bad_files.pop(path, None)
            except Exception as exc:  # noqa: BLE001
                # Keep last-known-good snapshot; warn once per bad file signature.
                if self._warned_bad_files.get(path) != sig:
                    self._warned_bad_files[path] = sig
                    logger.warning("lexicon snapshot skipped (%s): %s", path.name, exc)

        for stale in list(self._file_cache.keys()):
            if stale not in present:
                self._file_cache.pop(stale, None)

    def _refresh_overrides_locked(self) -> None:
        if not self.overrides_path.exists():
            self._overrides_sig = None
            self._overrides = UserLexiconOverrides()
            return
        try:
            st = self.overrides_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return
        if self._overrides_sig == sig:
            return
        self._overrides = load_overrides(self.overrides_path)
        self._overrides_sig = sig

    def snapshots(self) -> list[LexiconSnapshot]:
        with self._lock:
            self._refresh_locked()
            return [cf.snapshot for _, cf in sorted(self._file_cache.items(), key=lambda kv: kv[0].name)]

    def overrides(self) -> UserLexiconOverrides:
        with self._lock:
            self._refresh_overrides_locked()
            return self._overrides

    # ------------------------------------------------------------ feedback
    def _prune_recency_locked(self, now: float) -> None:
        cutoff = now - RECENCY_WINDOW_S
        for store in (self._recent_terms, self._recent_scopes, self._recent_corrections):
            stale = [k for k, ts in store.items() if ts < cutoff]
            for k in stale:
                store.pop(k, None)

    def record_committed_text(self, text: str) -> None:
        """Observe final committed text to warm session recency for matched terms & scopes."""
        if not text or not text.strip():
            return
        low = text.lower()
        now = time.monotonic()
        with self._lock:
            self._refresh_locked()
            self._prune_recency_locked(now)
            for cf in self._file_cache.values():
                for entry in cf.snapshot.entries:
                    if not entry.active:
                        continue
                    t_low = entry.term.lower()
                    if t_low in low:
                        self._recent_terms[t_low] = now
                        for sc in entry.scopes:
                            self._recent_scopes[sc] = now

    def record_correction(self, term: str) -> None:
        """Promote a term that needed Tier-2 correction so ASR sees it on the next turn."""
        clean = term.strip().lower()
        if not clean:
            return
        now = time.monotonic()
        with self._lock:
            self._prune_recency_locked(now)
            self._recent_corrections[clean] = now
            self._recent_terms[clean] = now

    # ------------------------------------------------------------ merging
    def _merged_entries_locked(
        self,
        *,
        manual_hotwords: Sequence[str] = (),
        manual_replacements: Sequence[tuple[str, str]] = (),
        manual_aliases: Sequence[dict[str, str]] = (),
        provider: str | None = "confucius-asr",
        endpoint: str | None = "",
        explicit_max_classification: str | None = None,
    ) -> tuple[list[LexiconEntry], list[tuple[str, str]], list[TypedContextualAlias], set[str]]:
        self._refresh_locked()
        ov = self._overrides
        blocked = ov.blocklist_lower

        # Collect merged entries keyed by lowercase term; preserve highest precedence
        merged: dict[str, LexiconEntry] = {}
        manual_keys: set[str] = set()

        def _upsert(entry: LexiconEntry, *, is_manual: bool = False) -> None:
            key = entry.term.lower()
            if key in blocked:
                return
            if is_manual:
                manual_keys.add(key)
            existing = merged.get(key)
            if existing is None:
                merged[key] = entry
                return
            # Explicit user overrides keep spelling & kind; otherwise higher priority wins
            prefer_new = False
            if existing.source != "user_override":
                if entry.source == "user_override":
                    prefer_new = True
                elif entry.priority > existing.priority:
                    prefer_new = True
                elif entry.priority == existing.priority and entry.term != entry.term.lower() and existing.term == existing.term.lower():
                    prefer_new = True
            term = entry.term if prefer_new else existing.term
            kind = entry.kind if prefer_new else existing.kind
            prio = max(existing.priority, entry.priority)
            meaning = entry.meaning if (prefer_new and entry.meaning) else (existing.meaning or entry.meaning)
            scopes = tuple(sorted(set(existing.scopes) | set(entry.scopes)))
            aliases = tuple(sorted(set(existing.aliases) | set(entry.aliases)))
            heard_map: dict[tuple[str, str], HeardAsRule] = {
                (h.heard.lower(), h.mode): h for h in existing.heard_as
            }
            for h in entry.heard_as:
                heard_map.setdefault((h.heard.lower(), h.mode), h)
            merged[key] = LexiconEntry(
                term=term,
                kind=kind,
                scopes=scopes,
                classification=max_classification(existing.classification, entry.classification),
                priority=prio,
                aliases=aliases,
                heard_as=tuple(heard_map.values()),
                meaning=meaning,
                active=existing.active or entry.active,
                updated_at=max(existing.updated_at, entry.updated_at),
                source="user_override"
                if "user_override" in (existing.source, entry.source)
                else (entry.source if prefer_new else existing.source),
            )

        # 1. Manual hotwords & replacement targets from legacy config/asr_context.
        #    When external snapshots are present, legacy manual entries participate
        #    fairly (priority 82) so stale config words cannot starve active
        #    snapshot entities; active words that also appear in snapshots inherit
        #    the snapshot's higher priority, scopes, and recency boosts.
        for raw in manual_hotwords:
            t = str(raw).strip()
            if len(t) >= 2:
                _upsert(LexiconEntry(term=t, kind="term", classification="public", priority=82, source="manual"), is_manual=True)
        for _src, dst in manual_replacements:
            t = str(dst).strip()
            if len(t) >= 2:
                _upsert(LexiconEntry(term=t, kind="term", classification="public", priority=84, source="manual"), is_manual=True)
        for al in manual_aliases:
            w = str(al.get("word") or "").strip()
            h = str(al.get("heard") or "").strip()
            m = str(al.get("meaning") or "").strip()
            k = str(al.get("kind") or "tool").strip().lower()
            if len(w) >= 2:
                rules = (HeardAsRule(heard=h, mode="contextual"),) if h else ()
                _upsert(
                    LexiconEntry(
                        term=w,
                        kind=k,
                        classification="public",
                        priority=86,
                        heard_as=rules,
                        meaning=m,
                        source="manual",
                    ),
                    is_manual=True,
                )

        # 2. User persistent overrides (highest precedence over external snapshots)
        for entry in ov.additions:
            _upsert(entry, is_manual=True)
        for rep in ov.replacements:
            dst = rep["dst"]
            src = rep["src"]
            mode = rep["mode"]
            _upsert(
                LexiconEntry(
                    term=dst,
                    kind=rep.get("kind") or "term",
                    classification="internal",
                    priority=99,
                    heard_as=(HeardAsRule(heard=src, mode=mode),),
                    meaning=rep.get("meaning") or "",
                    source="user_override",
                ),
                is_manual=True,
            )

        # 3. External LexiconSnapshot v1 files
        if self.enabled:
            for _, cf in sorted(self._file_cache.items(), key=lambda kv: kv[0].name):
                for entry in cf.snapshot.entries:
                    if not entry.active:
                        continue
                    _upsert(entry, is_manual=False)
                    # Also expose declared aliases as secondary searchable entries pointing to same scope/cls
                    for alias in entry.aliases:
                        if alias.lower() not in blocked and alias.lower() not in merged:
                            _upsert(
                                LexiconEntry(
                                    term=alias,
                                    kind=entry.kind,
                                    scopes=entry.scopes,
                                    classification=entry.classification,
                                    priority=max(1, entry.priority - 4),
                                    meaning=entry.meaning or f"{entry.term} 别名",
                                    active=True,
                                    updated_at=entry.updated_at,
                                    source=entry.source,
                                ),
                                is_manual=False,
                            )

        # 4. Mechanical outbound privacy gate
        allowed_entries = filter_entries_for_endpoint(
            merged.values(),
            provider=provider,
            endpoint=endpoint,
            explicit_max_classification=explicit_max_classification,
        )
        allowed_keys = {e.term.lower() for e in allowed_entries}

        # Build exact replacements and typed contextual aliases strictly from allowed entries + manual config
        exact_reps: list[tuple[str, str]] = []
        seen_exact: set[tuple[str, str]] = set()

        def _add_exact(src: str, dst: str) -> None:
            if not src or not dst or src == dst or dst.lower() in blocked:
                return
            key = (src.lower(), dst.lower())
            if key in seen_exact:
                return
            seen_exact.add(key)
            exact_reps.append((src, dst))

        for src, dst in manual_replacements:
            _add_exact(src, dst)
        for rep in ov.replacements:
            if rep["mode"] == "exact" and rep["dst"].lower() in allowed_keys:
                _add_exact(rep["src"], rep["dst"])

        ctx_aliases: list[TypedContextualAlias] = []
        seen_ctx: set[tuple[str, str]] = set()

        def _add_ctx(alias: TypedContextualAlias) -> None:
            if not alias.heard or not alias.word or alias.word.lower() in blocked:
                return
            key = (alias.heard.lower(), alias.word.lower())
            if key in seen_ctx:
                return
            seen_ctx.add(key)
            ctx_aliases.append(alias)

        for al in manual_aliases:
            h = str(al.get("heard") or "").strip()
            w = str(al.get("word") or "").strip()
            m = str(al.get("meaning") or "").strip()
            k = str(al.get("kind") or "tool").strip().lower()
            if h and w:
                _add_ctx(TypedContextualAlias(heard=h, word=w, kind=k, meaning=m, classification="public"))

        for entry in allowed_entries:
            for rule in entry.heard_as:
                if rule.mode == "exact":
                    _add_exact(rule.heard, entry.term)
                elif rule.mode == "contextual":
                    _add_ctx(
                        TypedContextualAlias(
                            heard=rule.heard,
                            word=entry.term,
                            kind=entry.kind,
                            meaning=entry.meaning or entry.kind,
                            scopes=entry.scopes,
                            classification=entry.classification,
                        )
                    )

        return allowed_entries, exact_reps, ctx_aliases, manual_keys

    # ------------------------------------------------------------ Tier 1 & Tier 2
    def select_tier1_hotwords(
        self,
        *,
        manual_hotwords: Sequence[str] = (),
        manual_replacements: Sequence[tuple[str, str]] = (),
        manual_aliases: Sequence[dict[str, str]] = (),
        auto_hotwords: Sequence[str] = (),
        provider: str | None = "confucius-asr",
        endpoint: str | None = "",
        explicit_max_classification: str | None = None,
        max_hotwords: int | None = None,
        desktop_context: DesktopContext | None = None,
    ) -> list[str]:
        """Select dynamically ranked Top-K hotwords for the ASR ``system_prompt``."""
        limit = self.tier1_max_hotwords if max_hotwords is None else max(0, int(max_hotwords))
        if limit == 0:
            return []

        ctx = desktop_context if desktop_context is not None else self._context_cache.current()
        now = time.monotonic()

        with self._lock:
            self._prune_recency_locked(now)
            entries, _exact, _aliases, manual_keys = self._merged_entries_locked(
                manual_hotwords=manual_hotwords,
                manual_replacements=manual_replacements,
                manual_aliases=manual_aliases,
                provider=provider,
                endpoint=endpoint,
                explicit_max_classification=explicit_max_classification,
            )
            blocked = self._overrides.blocklist_lower
            known_scopes = sorted({sc for e in entries for sc in e.scopes})
            scope_hints = match_scope_hints(ctx, rules=self._context_rules, known_scopes=known_scopes)

            scored: list[tuple[float, int, str]] = []
            for idx, entry in enumerate(entries):
                key = entry.term.lower()
                is_override = entry.source == "user_override"
                score = float(entry.priority)
                if is_override:
                    score += 40.0
                strength = scope_match_strength(entry.scopes, scope_hints)
                if strength == 2:
                    score += 30.0
                elif strength == 1:
                    score += 10.0
                if key in self._recent_corrections:
                    score += 35.0
                if key in self._recent_terms:
                    score += 25.0
                elif any(sc in self._recent_scopes for sc in entry.scopes):
                    score += 12.0
                scored.append((score, -idx, entry.term))

            scored.sort(key=lambda item: (-item[0], -item[1], item[2].lower()))
            selected: list[str] = []
            seen: set[str] = set()
            for _score, _neg_idx, term in scored:
                key = term.lower()
                if key in seen or key in blocked:
                    continue
                seen.add(key)
                selected.append(term)
                if len(selected) >= limit:
                    break

            # Fill any remaining room with auto-learned terms (never crowding out structured sources)
            if len(selected) < limit:
                for raw in auto_hotwords:
                    t = str(raw).strip()
                    key = t.lower()
                    if not t or key in seen or key in blocked:
                        continue
                    seen.add(key)
                    selected.append(t)
                    if len(selected) >= limit:
                        break
            return selected

    def build_tier2_bundle(
        self,
        *,
        manual_hotwords: Sequence[str] = (),
        manual_replacements: Sequence[tuple[str, str]] = (),
        manual_aliases: Sequence[dict[str, str]] = (),
        auto_hotwords: Sequence[str] = (),
        provider: str | None = "jev",
        endpoint: str | None = "",
        explicit_max_classification: str | None = None,
    ) -> Tier2Lexicon:
        """Build full Tier-2 correction bundle (untruncated up to ``tier2_max_terms``)."""
        with self._lock:
            entries, exact_reps, ctx_aliases, _manual_keys = self._merged_entries_locked(
                manual_hotwords=manual_hotwords,
                manual_replacements=manual_replacements,
                manual_aliases=manual_aliases,
                provider=provider,
                endpoint=endpoint,
                explicit_max_classification=explicit_max_classification,
            )
            blocked = self._overrides.blocklist_lower
            entries.sort(key=lambda e: (-e.priority, e.term.lower(), e.term))

            terms: list[str] = []
            entries_by_term: dict[str, LexiconEntry] = {}
            seen: set[str] = set()
            for entry in entries:
                key = entry.term.lower()
                if key in seen or key in blocked:
                    continue
                seen.add(key)
                terms.append(entry.term)
                entries_by_term[entry.term] = entry
                if len(terms) >= self.tier2_max_terms:
                    break

            if len(terms) < self.tier2_max_terms:
                for raw in auto_hotwords:
                    t = str(raw).strip()
                    key = t.lower()
                    if not t or key in seen or key in blocked:
                        continue
                    seen.add(key)
                    terms.append(t)
                    if len(terms) >= self.tier2_max_terms:
                        break

            return Tier2Lexicon(
                terms=tuple(terms),
                exact_replacements=tuple(exact_reps),
                contextual_aliases=tuple(ctx_aliases),
                entries_by_term=entries_by_term,
            )

    def status(
        self,
        *,
        provider: str | None = "confucius-asr",
        endpoint: str | None = "",
    ) -> dict[str, Any]:
        with self._lock:
            self._refresh_locked()
            snaps = [
                {
                    "source": cf.snapshot.source,
                    "path": cf.snapshot.path,
                    "generated_at": cf.snapshot.generated_at,
                    "entries": len(cf.snapshot.entries),
                }
                for _, cf in sorted(self._file_cache.items(), key=lambda kv: kv[0].name)
            ]
            ov = self._overrides
        tier1 = self.select_tier1_hotwords(provider=provider, endpoint=endpoint)
        tier2 = self.build_tier2_bundle(provider=provider, endpoint=endpoint)
        return {
            "enabled": self.enabled,
            "lexicon_dir": str(self.lexicon_dir),
            "overrides_path": str(self.overrides_path),
            "snapshots": snaps,
            "override_additions": len(ov.additions),
            "override_replacements": len(ov.replacements),
            "blocklist_count": len(ov.blocklist),
            "tier1_count": len(tier1),
            "tier1_preview": tier1[:20],
            "tier2_terms": len(tier2.terms),
            "tier2_exact_replacements": len(tier2.exact_replacements),
            "tier2_contextual_aliases": len(tier2.contextual_aliases),
        }
