"""stableprefix — keep an agent harness's request prefix stable.

Four independent parts:

- :class:`~stableprefix.store.SessionStore`: byte-exact, verified session history
- :class:`~stableprefix.ledger.CapabilityLedger`: tool/skill/subagent changes
- :class:`~stableprefix.check.LayoutCheck`: catch cache-breaking content
- :class:`~stableprefix.track.CacheTracker`: per-request cache accounting
"""

from .canonical import canonical_json, normalize_text
from .check import Finding, LayoutCheck, LayoutError
from .ledger import CapabilityLedger, Plan, Policy
from .matrix import Target, load_matrix, lookup
from .sections import split_request
from .store import ConflictError, RebuildDriftError, SessionStore
from .track import CacheTracker
from .usage import Pricing, Usage, normalize_usage

__version__ = "0.1.0"

__all__ = [
    "CacheTracker", "CapabilityLedger", "ConflictError", "Finding", "LayoutCheck", "LayoutError",
    "Plan", "Policy", "Pricing", "RebuildDriftError", "SessionStore", "Target", "Usage",
    "canonical_json", "load_matrix", "lookup", "normalize_text", "normalize_usage", "split_request",
]
