"""stableprefix — keep an agent harness's prompt cache warm without hurting the agent.

Small, independent parts; use any subset:

- :mod:`~stableprefix.layout`: order content by how often it changes and place breakpoints
- :mod:`~stableprefix.params`: request settings that silently break the cache
- :mod:`~stableprefix.context`: trim history in batches instead of every turn
- :mod:`~stableprefix.ledger`: tool, MCP, skill and subagent changes
- :mod:`~stableprefix.store`: byte-exact, verified session history
- :mod:`~stableprefix.warmth`: TTL choice, keep-alive, subagent fan-out
- :mod:`~stableprefix.routing`: keep a session on the cache that holds its prefix
- :mod:`~stableprefix.check`: catch cache-breaking requests before they are sent
- :mod:`~stableprefix.track`: per-request cache accounting and miss attribution
"""

from .canonical import canonical_json, normalize_text
from .check import Finding, LayoutCheck, LayoutError
from .context import ContextDecision, ContextManager, ContextPolicy, clear_tool_results
from .layout import Layout, LayoutConfig, LayoutPlanner, Segment, turn_message
from .ledger import CapabilityLedger, Plan, Policy
from .matrix import Target, load_matrix, lookup
from .params import ParamChange, ParamGuard, param_changes
from .routing import cache_key, failover_cost, pick_endpoint, sharded_key
from .sections import split_request
from .store import ConflictError, RebuildDriftError, SessionStore
from .track import CacheTracker
from .usage import Pricing, Usage, normalize_usage
from .warmth import TTLAdvisor, fanout, keepalive_worth

__version__ = "0.2.0"

__all__ = [
    "CacheTracker", "CapabilityLedger", "ConflictError", "ContextDecision", "ContextManager", "ContextPolicy",
    "Finding", "Layout", "LayoutCheck", "LayoutConfig", "LayoutError", "LayoutPlanner", "ParamChange", "ParamGuard",
    "Plan", "Policy", "Pricing", "RebuildDriftError", "Segment", "SessionStore", "TTLAdvisor", "Target", "Usage",
    "cache_key", "canonical_json", "clear_tool_results", "failover_cost", "fanout", "keepalive_worth", "load_matrix",
    "lookup", "normalize_text", "normalize_usage", "param_changes", "pick_endpoint", "sharded_key", "split_request",
    "turn_message",
]
