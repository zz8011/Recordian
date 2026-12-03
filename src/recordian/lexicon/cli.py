"""CLI for inspecting and managing Recordian's dynamic lexicon (`recordian-lex`).

Examples:
    recordian-lex status
    recordian-lex fix "本理论→本体论" --contextual --meaning "知识图谱项目术语"
    recordian-lex add "北冥引擎" --kind project --scope org/wonderx/beiming
    recordian-lex block "看一"
    recordian-lex search "Orca"
    recordian-lex clean-auto
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from ..auto_lexicon import AutoLexicon
from ..runtime_config import DEFAULT_AUTO_LEXICON_DB
from .overrides import (
    DEFAULT_OVERRIDES_PATH,
    add_blocklist_term,
    add_override_fix,
    add_override_term,
    remove_blocklist_term,
)
from .registry import DEFAULT_LEXICON_DIR, LexiconRegistry
from .schema import VALID_KINDS

_PAIR_RE = re.compile(r"^\s*(.+?)\s*(?:->|→|=>|＝>)\s*(.+?)\s*$")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="recordian-lex", description="Recordian dynamic lexicon manager")
    ap.add_argument("--lexicon-dir", default=DEFAULT_LEXICON_DIR, help="External LexiconSnapshot v1 directory")
    ap.add_argument("--overrides", default=DEFAULT_OVERRIDES_PATH, help="User overrides JSON file")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status", help="Show loaded lexicon snapshots, overrides, and Tier-1/Tier-2 counts")
    p.add_argument("--provider", default="confucius-asr")
    p.add_argument("--endpoint", default="ws://127.0.0.1:8321/asr_stream_api_v1")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("add", help="Add or update a high-priority user term")
    p.add_argument("term")
    p.add_argument("--kind", choices=sorted(VALID_KINDS), default="term")
    p.add_argument("--meaning", default="")
    p.add_argument("--scope", action="append", default=[])
    p.add_argument("--priority", type=int, default=98)
    p.add_argument("--classification", choices=("public", "internal", "confidential", "owner_only"), default="internal")

    p = sub.add_parser("fix", help='Persist a mishearing fix ("错词→正词")')
    p.add_argument("mapping", help='Mapping in "heard→word" or "heard->word" syntax')
    p.add_argument("--contextual", action="store_true", help="Judge via Jev instead of unconditional replacement")
    p.add_argument("--meaning", default="")
    p.add_argument("--kind", choices=sorted(VALID_KINDS), default="term")

    p = sub.add_parser("block", help="Block a noisy term from all sources")
    p.add_argument("term")

    p = sub.add_parser("unblock", help="Remove a term from the blocklist")
    p.add_argument("term")

    p = sub.add_parser("search", help="Search loaded lexicon entries")
    p.add_argument("query")

    p = sub.add_parser("clean-auto", help="Prune invalid/fragment terms from auto_lexicon.db")
    p.add_argument("--db", default=DEFAULT_AUTO_LEXICON_DB)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    reg = LexiconRegistry(lexicon_dir=args.lexicon_dir, overrides_path=args.overrides)

    if args.cmd == "status":
        info = reg.status(provider=args.provider, endpoint=args.endpoint)
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print(f"Lexicon dir: {info['lexicon_dir']} ({len(info['snapshots'])} snapshot(s))")
            for snap in info["snapshots"]:
                print(f"  - {snap['source']}: {snap['entries']} entries ({snap['path']})")
            print(
                f"Overrides: +{info['override_additions']} terms, "
                f"{info['override_replacements']} fixes, {info['blocklist_count']} blocked"
            )
            print(
                f"Tier-1 hot set: {info['tier1_count']} | "
                f"Tier-2: {info['tier2_terms']} terms, "
                f"{info['tier2_exact_replacements']} exact fixes, "
                f"{info['tier2_contextual_aliases']} contextual aliases"
            )
        return 0

    if args.cmd == "add":
        out = add_override_term(
            args.overrides,
            term=args.term,
            kind=args.kind,
            meaning=args.meaning,
            scopes=args.scope,
            priority=args.priority,
            classification=args.classification,
        )
        print(f"Added {args.term!r} -> {out}")
        return 0

    if args.cmd == "fix":
        m = _PAIR_RE.match(args.mapping)
        if not m:
            sys.stderr.write('Invalid mapping syntax; expected "错词→正词" or "heard->word"\n')
            return 2
        src, dst = m.group(1).strip(), m.group(2).strip()
        mode = "contextual" if args.contextual else "exact"
        out = add_override_fix(
            args.overrides,
            src=src,
            dst=dst,
            mode=mode,
            meaning=args.meaning,
            kind=args.kind,
        )
        print(f"Saved {mode} fix {src!r} → {dst!r} -> {out}")
        return 0

    if args.cmd == "block":
        out = add_blocklist_term(args.overrides, args.term)
        print(f"Blocked {args.term!r} -> {out}")
        return 0

    if args.cmd == "unblock":
        out = remove_blocklist_term(args.overrides, args.term)
        print(f"Unblocked {args.term!r} -> {out}")
        return 0

    if args.cmd == "search":
        q = args.query.strip().lower()
        bundle = reg.build_tier2_bundle(provider="confucius-asr", endpoint="ws://127.0.0.1:8321/asr_stream_api_v1")
        matches = []
        for term, entry in bundle.entries_by_term.items():
            hay = " ".join([term, entry.meaning, *entry.aliases, *(h.heard for h in entry.heard_as)]).lower()
            if q in hay:
                matches.append(
                    {
                        "term": entry.term,
                        "kind": entry.kind,
                        "priority": entry.priority,
                        "classification": entry.classification,
                        "scopes": list(entry.scopes),
                        "meaning": entry.meaning,
                        "heard_as": [{"heard": h.heard, "mode": h.mode} for h in entry.heard_as],
                    }
                )
        print(json.dumps({"query": args.query, "count": len(matches), "matches": matches}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "clean-auto":
        db_path = Path(args.db).expanduser()
        if not db_path.exists():
            print(f"No auto_lexicon DB at {db_path}")
            return 0
        lex = AutoLexicon(db_path=db_path)
        try:
            removed = lex.prune_invalid()
        finally:
            lex.close()
        print(f"Pruned {removed} invalid/fragment terms from {db_path}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
