from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path

from .hotword_corrector import _hotword_variant_key

_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{1,31}")
_CJK_BLOCK_RE = re.compile(r"[\u4e00-\u9fff]+")

_STOPWORDS = {
    "这个",
    "那个",
    "我们",
    "你们",
    "他们",
    "就是",
    "然后",
    "可以",
    "一下",
    "没有",
    "还是",
    "因为",
    "所以",
    "如果",
    "但是",
    "的话",
    "已经",
    "现在",
    "时候",
    "什么",
    "怎么",
    "不是",
    "还有",
    "自己",
    "东西",
    "进行",
    "以及",
    "一个",
    "帮我",
    "好的",
    "应该",
    "觉得",
    "感觉",
    "好像",
    "对吧",
    "是吧",
    "是不是",
    "为什么",
    "这么",
    "那么",
    "这样",
    "那样",
    "这里",
    "那里",
    "哪里",
    "知道",
    "看到",
    "发现",
    "需要",
    "希望",
    "继续",
    "开始",
    "可能",
    "或者",
    "里面",
    "其实",
    "能够",
    "一些",
    "看看",
    "说话",
    "回复",
    "问题",
    "事情",
    "比如说",
    "比如",
    "之后",
    "之前",
    "以后",
    "刚才",
    "这边",
    "那边",
    "确实",
    "大概",
    "一般",
    "一定",
    "一直",
    "一起",
    "一样",
    "一点",
    "看一",
    "说一",
    "做一",
    "试一",
    "查一",
    "找一",
    "问一",
    "写一",
    "改一",
    "跑一",
    "ok",
    "yes",
    "no",
    "hi",
    "hey",
    "the",
    "and",
    "that",
    "with",
    "this",
    "from",
    "have",
    "your",
    "you",
}

# CJK tokens starting or ending with one of these characters are almost always
# sentence fragments (口语碎块), not domain terms — e.g. "的这个", "我现在",
# "是不是", "个项目". They pollute the hotword channel and dilute real hotwords.
_CJK_BOUNDARY_GLUE_CHARS = frozenset("的了是我不在你他她它这那有没很也都就嘛吗呢吧啊哦嗯么得着呢啦个")


def _normalize_term(term: str) -> str | None:
    token = term.strip()
    if not token:
        return None
    if token.isascii():
        token = token.lower()
    if len(token) < 2 or len(token) > 32:
        return None
    if token.isdigit():
        return None
    if token in _STOPWORDS:
        return None
    if not token.isascii():
        if token[0] in _CJK_BOUNDARY_GLUE_CHARS or token[-1] in _CJK_BOUNDARY_GLUE_CHARS:
            return None
        # Fragments cut from spoken sentences usually embed a common phrase
        # inside them ("觉得这个" contains "觉得" / "这个") — reject those too.
        for stopword in _STOPWORDS:
            if not stopword.isascii() and stopword in token:
                return None
    return token


def extract_terms(text: str) -> list[str]:
    if not text.strip():
        return []

    found: set[str] = set()

    for raw in _ASCII_TOKEN_RE.findall(text):
        token = _normalize_term(raw)
        if token:
            found.add(token)

    for block in _CJK_BLOCK_RE.findall(text):
        block = block.strip()
        if len(block) < 2:
            continue

        if len(block) <= 8:
            token = _normalize_term(block)
            if token:
                found.add(token)
            continue

        # Long CJK blocks are usually whole sentences. Extract a bounded amount
        # of short ngrams so repeated domain terms can still be learned.
        emitted = 0
        for n in (4, 3, 2):
            if len(block) < n:
                continue
            for i in range(0, len(block) - n + 1):
                token = _normalize_term(block[i : i + n])
                if token:
                    found.add(token)
                emitted += 1
                if emitted >= 24:
                    break
            if emitted >= 24:
                break

    return sorted(found)


class AutoLexicon:
    def __init__(
        self,
        *,
        db_path: Path | str,
        max_hotwords: int = 40,
        min_accepts: int = 2,
        max_terms: int = 5000,
        max_auto_hotwords: int = 15,
    ) -> None:
        self.db_path = Path(db_path).expanduser()
        self.max_hotwords = max(0, int(max_hotwords))
        self.min_accepts = max(1, int(min_accepts))
        self.max_terms = max(100, int(max_terms))
        # Auto-learned terms get a separate, smaller quota so they can never
        # crowd out manual hotwords or dominate the ASR context.
        self.max_auto_hotwords = max(0, int(max_auto_hotwords))
        self._lock = threading.RLock()
        self._updates_since_prune = 0
        self._closed = False

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lexicon_terms (
                    term TEXT PRIMARY KEY,
                    seen_count INTEGER NOT NULL DEFAULT 0,
                    accept_count INTEGER NOT NULL DEFAULT 0,
                    last_seen INTEGER NOT NULL DEFAULT 0,
                    last_accept INTEGER NOT NULL DEFAULT 0,
                    blocked INTEGER NOT NULL DEFAULT 0,
                    last_source TEXT NOT NULL DEFAULT '',
                    confirm_count INTEGER NOT NULL DEFAULT 0,
                    strike_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_lexicon_terms_rank
                ON lexicon_terms(blocked, accept_count DESC, last_accept DESC)
                """
            )
            self._migrate_locked()

    def _migrate_locked(self) -> None:
        """Add source columns. Existing rows stay; nothing is deleted."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(lexicon_terms)")}
        if "last_source" not in columns:
            self._conn.execute("ALTER TABLE lexicon_terms ADD COLUMN last_source TEXT NOT NULL DEFAULT ''")
        if "confirm_count" not in columns:
            self._conn.execute("ALTER TABLE lexicon_terms ADD COLUMN confirm_count INTEGER NOT NULL DEFAULT 0")
        if "strike_count" not in columns:
            self._conn.execute("ALTER TABLE lexicon_terms ADD COLUMN strike_count INTEGER NOT NULL DEFAULT 0")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS lexicon_term_sources (
                term TEXT NOT NULL,
                source TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                last_seen INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (term, source)
            )
            """
        )

    def compose_hotwords(self, base_hotwords: list[str]) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        seen_variant_keys: set[str] = set()
        for raw in base_hotwords:
            token = str(raw).strip()
            if not token:
                continue
            if token in seen:
                continue
            seen.add(token)
            seen_variant_keys.add(_hotword_variant_key(token))
            merged.append(token)

        if self.max_hotwords <= 0 or self.max_auto_hotwords <= 0:
            return merged
        if len(merged) >= self.max_hotwords:
            return merged[: self.max_hotwords]

        auto_budget = min(self.max_auto_hotwords, self.max_hotwords - len(merged))
        auto_added = 0
        with self._lock:
            # Promotion gate (anti self-poisoning): a term is eligible only
            # when it has real evidence behind it —
            #   * the legacy/confirmed accept counter reached min_accepts, or
            #   * the user explicitly confirmed it once, or
            #   * it was observed at least min_accepts times in text that a
            #     deterministic correction or an LLM refine produced
            #     (sources 'corrected' / 'refined').
            # Observations from raw ASR output alone NEVER promote: a
            # repeated recognition error must not bias future recognition.
            # Terms the user rejected (strike_count > 0) stay out until a
            # later user confirmation clears the strikes.
            cursor = self._conn.execute(
                """
                SELECT t.term
                FROM lexicon_terms t
                LEFT JOIN (
                    SELECT term, SUM(count) AS qualifying
                    FROM lexicon_term_sources
                    WHERE source IN ('corrected', 'refined')
                    GROUP BY term
                ) q ON q.term = t.term
                WHERE t.blocked = 0
                  AND t.strike_count = 0
                  AND (
                        t.accept_count >= ?
                        OR t.confirm_count >= 1
                        OR COALESCE(q.qualifying, 0) >= ?
                      )
                ORDER BY t.confirm_count DESC,
                         (t.accept_count + COALESCE(q.qualifying, 0)) DESC,
                         t.last_accept DESC
                LIMIT ?
                """,
                (self.min_accepts, self.min_accepts, self.max_terms),
            )
            for (term,) in cursor:
                if auto_added >= auto_budget:
                    break
                token = str(term).strip()
                if not token or _normalize_term(token) is None:
                    continue
                if token in seen:
                    continue
                variant_key = _hotword_variant_key(token)
                # Skip learned variants of manual hotwords (e.g. "CodeX" when the
                # manual list already has "Codex") — the manual form always wins.
                if variant_key in seen_variant_keys:
                    continue
                seen.add(token)
                seen_variant_keys.add(variant_key)
                merged.append(token)
                auto_added += 1
        return merged

    def observe_accepted(self, text: str, source: str | None = None) -> int:
        """Record learnable terms.

        ``source=None`` is the legacy caller used by today's postprocess.
        It still increments ``accept_count`` so that historical injection
        keeps working. The stored source is ``legacy``, not
        ``user_confirmed``.

        ``source='user_confirmed'`` is the only confirmation. It increments
        ``accept_count`` and ``confirm_count``.

        ``source='asr'``, ``'refined'``, and ``'corrected'`` increment
        ``seen_count`` only; they never touch ``accept_count`` or
        ``confirm_count``. Promotion is decided in ``compose_hotwords``:
        raw-``asr`` observations never qualify on their own, while
        ``corrected``/``refined`` observations count toward the
        ``min_accepts`` threshold as qualifying evidence. Any other
        explicit source is recorded the same way as ``asr``.
        """
        terms = extract_terms(text)
        if not terms:
            return 0

        if source is None:
            source_name = "legacy"
            confirmed = False
            legacy_accept = True
        elif source == "user_confirmed":
            source_name = "user_confirmed"
            confirmed = True
            legacy_accept = False
        else:
            source_name = str(source)
            confirmed = False
            legacy_accept = False

        now_ts = int(time.time())
        with self._lock:
            with self._conn:
                for term in terms:
                    self._observe_term_locked(
                        term,
                        now_ts,
                        source_name=source_name,
                        confirmed=confirmed,
                        legacy_accept=legacy_accept,
                    )
            self._updates_since_prune += len(terms)
            if self._updates_since_prune >= 128:
                self._prune_to_limit_locked()
                self._updates_since_prune = 0
        return len(terms)

    def _observe_term_locked(
        self,
        term: str,
        now_ts: int,
        *,
        source_name: str,
        confirmed: bool,
        legacy_accept: bool,
    ) -> None:
        if confirmed:
            self._conn.execute(
                """
                INSERT INTO lexicon_terms (
                    term, seen_count, accept_count, last_seen, last_accept, blocked,
                    last_source, confirm_count, strike_count
                ) VALUES (?, 1, 1, ?, ?, 0, ?, 1, 0)
                ON CONFLICT(term) DO UPDATE SET
                    seen_count = seen_count + 1,
                    accept_count = accept_count + 1,
                    confirm_count = confirm_count + 1,
                    strike_count = 0,
                    last_seen = excluded.last_seen,
                    last_accept = excluded.last_accept,
                    last_source = excluded.last_source
                """,
                (term, now_ts, now_ts, source_name),
            )
        elif legacy_accept:
            self._conn.execute(
                """
                INSERT INTO lexicon_terms (
                    term, seen_count, accept_count, last_seen, last_accept, blocked,
                    last_source, confirm_count
                ) VALUES (?, 1, 1, ?, ?, 0, 'legacy', 0)
                ON CONFLICT(term) DO UPDATE SET
                    seen_count = seen_count + 1,
                    accept_count = accept_count + 1,
                    last_seen = excluded.last_seen,
                    last_accept = excluded.last_accept,
                    last_source = 'legacy'
                """,
                (term, now_ts, now_ts),
            )
        else:
            self._conn.execute(
                """
                INSERT INTO lexicon_terms (
                    term, seen_count, accept_count, last_seen, last_accept, blocked,
                    last_source, confirm_count
                ) VALUES (?, 1, 0, ?, 0, 0, ?, 0)
                ON CONFLICT(term) DO UPDATE SET
                    seen_count = seen_count + 1,
                    last_seen = excluded.last_seen,
                    last_source = excluded.last_source
                """,
                (term, now_ts, source_name),
            )
        self._conn.execute(
            """
            INSERT INTO lexicon_term_sources (term, source, count, last_seen)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(term, source) DO UPDATE SET
                count = count + 1,
                last_seen = excluded.last_seen
            """,
            (term, source_name, now_ts),
        )

    def record_user_rejection(self, text: str) -> int:
        """Record that the user rejected the learned terms in ``text``.

        Each extracted term gains a strike. A struck term is excluded from
        hotword promotion until a later ``user_confirmed`` observation
        clears its strikes — a term the user deleted or rewrote must not
        sail back into the ASR context on pipeline evidence alone. Terms
        never seen before are created with a strike so a rejected coinage
        cannot promote later without confirmation either. Returns the
        number of terms struck.
        """
        terms = extract_terms(text)
        if not terms:
            return 0
        now_ts = int(time.time())
        with self._lock:
            with self._conn:
                for term in terms:
                    self._conn.execute(
                        """
                        INSERT INTO lexicon_terms (
                            term, seen_count, accept_count, last_seen, last_accept,
                            blocked, last_source, confirm_count, strike_count
                        ) VALUES (?, 1, 0, ?, 0, 0, 'user_rejected', 0, 1)
                        ON CONFLICT(term) DO UPDATE SET
                            strike_count = strike_count + 1,
                            last_seen = excluded.last_seen
                        """,
                        (term, now_ts),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO lexicon_term_sources (term, source, count, last_seen)
                        VALUES (?, 'user_rejected', 1, ?)
                        ON CONFLICT(term, source) DO UPDATE SET
                            count = count + 1,
                            last_seen = excluded.last_seen
                        """,
                        (term, now_ts),
                    )
        return len(terms)

    def term_info(self, term: str) -> dict[str, object] | None:
        """Return stored counts for an exact term, including source rows."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT term, seen_count, accept_count, confirm_count, last_source, blocked,
                       strike_count
                FROM lexicon_terms
                WHERE term = ?
                """,
                (term,),
            ).fetchone()
            if row is None:
                return None
            sources = dict(
                self._conn.execute(
                    "SELECT source, count FROM lexicon_term_sources WHERE term = ?",
                    (term,),
                )
            )
        return {
            "term": row[0],
            "seen_count": row[1],
            "accept_count": row[2],
            "confirm_count": row[3],
            "last_source": row[4],
            "blocked": row[5],
            "strike_count": row[6],
            "sources": sources,
        }

    def _prune_to_limit_locked(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                DELETE FROM lexicon_terms
                WHERE term IN (
                    SELECT term
                    FROM lexicon_terms
                    ORDER BY accept_count DESC, last_accept DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (self.max_terms,),
            )
            self._conn.execute(
                """
                DELETE FROM lexicon_term_sources
                WHERE term NOT IN (SELECT term FROM lexicon_terms)
                """
            )

    def prune_invalid(self) -> int:
        """Delete stored terms that no longer pass ``_normalize_term``.

        Older versions learned spoken-language fragments (口语碎块) such as
        "的这个" or "是不是"; calling this once cleans up existing databases.
        Returns the number of removed terms.
        """
        with self._lock:
            with self._conn:
                rows = self._conn.execute("SELECT term FROM lexicon_terms").fetchall()
                invalid = [term for (term,) in rows if _normalize_term(str(term)) is None]
                if not invalid:
                    return 0
                self._conn.executemany(
                    "DELETE FROM lexicon_terms WHERE term = ?",
                    [(term,) for term in invalid],
                )
                self._conn.executemany(
                    "DELETE FROM lexicon_term_sources WHERE term = ?",
                    [(term,) for term in invalid],
                )
            return len(invalid)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._conn.close()
            self._closed = True

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
