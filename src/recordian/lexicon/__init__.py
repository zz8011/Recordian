"""Pluggable two-tier dynamic lexicon subsystem for Recordian."""

from .context import DesktopContext, DesktopContextCache, match_scope_hints, probe_hyprland_window
from .overrides import (
    DEFAULT_OVERRIDES_PATH,
    UserLexiconOverrides,
    add_blocklist_term,
    add_override_fix,
    add_override_term,
    load_overrides,
    remove_blocklist_term,
    save_overrides,
)
from .privacy import endpoint_locality, filter_entries_for_endpoint, max_allowed_classification
from .registry import (
    DEFAULT_LEXICON_DIR,
    DEFAULT_TIER1_MAX_HOTWORDS,
    DEFAULT_TIER2_MAX_TERMS,
    LexiconRegistry,
    Tier2Lexicon,
)
from .schema import (
    CLASSIFICATION_RANK,
    SCHEMA_VERSION,
    VALID_HEARD_MODES,
    VALID_KINDS,
    HeardAsRule,
    LexiconEntry,
    LexiconSnapshot,
    TypedContextualAlias,
    classification_rank,
    parse_snapshot_dict,
)

__all__ = [
    "CLASSIFICATION_RANK",
    "DEFAULT_LEXICON_DIR",
    "DEFAULT_OVERRIDES_PATH",
    "DEFAULT_TIER1_MAX_HOTWORDS",
    "DEFAULT_TIER2_MAX_TERMS",
    "DesktopContext",
    "DesktopContextCache",
    "HeardAsRule",
    "LexiconEntry",
    "LexiconRegistry",
    "LexiconSnapshot",
    "SCHEMA_VERSION",
    "Tier2Lexicon",
    "TypedContextualAlias",
    "UserLexiconOverrides",
    "VALID_HEARD_MODES",
    "VALID_KINDS",
    "add_blocklist_term",
    "add_override_fix",
    "add_override_term",
    "classification_rank",
    "endpoint_locality",
    "filter_entries_for_endpoint",
    "load_overrides",
    "match_scope_hints",
    "max_allowed_classification",
    "parse_snapshot_dict",
    "probe_hyprland_window",
    "remove_blocklist_term",
    "save_overrides",
]
