"""Keeping the cache warm: TTL choice, keep-alive, and subagent fan-out.

A cache entry lives for its TTL after it was last read or written (measured
from the start of that request). If the next request comes later, the whole
prefix is written again. So the right TTL depends on how long the gaps
between requests are, and gaps include the user thinking, long tool calls
(a test suite, a build, a slow API), and approvals.

Per prefix token, with read price ``r`` and a write price ``w_T`` for TTL ``T``,
the next request after a gap ``g`` costs ``r`` if ``g <= T``, else ``w_T``,
plus one write ``w_T`` at the start. :class:`TTLAdvisor` keeps recent gaps
and picks the TTL with the lowest average. With Anthropic prices (5m write
1.25, 1h write 2.0), one avoided re-write pays for the higher 1-hour write
price, so the 1-hour TTL wins once sessions regularly pause between 5 and
60 minutes.

Change the TTL only when the cache is cold anyway (after an expiry, a
rebuild, a model switch). Moving a warm prefix to a longer TTL writes it
again at the higher price.

A keep-alive request (a tiny request that reads the cache to refresh it) is
worth sending when ``p_return * (w - r) > r``: the chance that the user comes
back within the next TTL window, times what a miss would cost, beats the cost
of one read.

For parallel subagents that share a prefix, a cache entry only becomes
readable once the first response starts. :func:`fanout` runs the first task
alone until it signals its first token, then runs the rest in parallel, so
they read the cache instead of all writing it.
"""

from __future__ import annotations

import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable, Sequence

from .matrix import Target, lookup


def expected_cost(gaps: Sequence[float], ttl_seconds: float, write: float, read: float) -> float:
    """Average prefix cost per request (base-input units per prefix token), including the first write."""
    return (write + sum(read if g <= ttl_seconds else write for g in gaps)) / (len(gaps) + 1)


class TTLAdvisor:
    """Choose a TTL from observed gaps between requests of one session or agent type."""

    def __init__(self, options: dict[str, tuple[float, float]], read: float, *, window: int = 50,
                 min_samples: int = 5, pause_seconds: float = 30.0, default: str | None = None) -> None:
        """``min_samples`` counts *pauses* (gaps longer than ``pause_seconds``): the
        short gaps inside an agent's tool loop say nothing about which TTL fits."""
        if not options:
            raise ValueError("need at least one TTL option")
        self.options = options
        self.read = read
        self.gaps: deque[float] = deque(maxlen=window)
        self.min_samples = min_samples
        self.pause_seconds = pause_seconds
        self.default = default or min(options, key=lambda k: options[k][0])
        self._last: float | None = None

    @classmethod
    def for_target(cls, target: Target | tuple[str, str, str], **kw: Any) -> "TTLAdvisor":
        e = lookup(target)
        return cls(e.ttl_table(), float(e.read_multiplier or 0.1), default=e.default_ttl(), **kw)

    def observe(self, t_sent: float) -> None:
        """Call with the send time of each request."""
        if self._last is not None:
            self.gaps.append(max(0.0, t_sent - self._last))
        self._last = t_sent

    def costs(self) -> dict[str, float]:
        return {k: expected_cost(list(self.gaps), life, w, self.read) for k, (life, w) in self.options.items()}

    def recommend(self) -> str:
        if sum(1 for g in self.gaps if g > self.pause_seconds) < self.min_samples:
            return self.default
        costs = self.costs()
        return min(costs, key=lambda k: (costs[k], self.options[k][0]))

    def recommend_at(self, now: float) -> str:
        """Recommendation that also counts the gap since the last request (call just before sending)."""
        if self._last is None:
            return self.recommend()
        self.gaps.append(max(0.0, now - self._last))
        try:
            return self.recommend()
        finally:
            self.gaps.pop()


def keepalive_worth(p_return: float, read: float, write: float, overhead: float = 0.0) -> bool:
    """Is one keep-alive read worth it, given the chance the user returns in the next window?

    ``overhead`` is any extra cost of the ping (output tokens), as a fraction
    of a prefix read.
    """
    return p_return * (write - read) > read * (1 + overhead)


def fanout(tasks: Iterable[Any], call: Callable[[Any, threading.Event], Any], *, max_workers: int = 8,
           warm_first: bool = True) -> list[Any]:
    """Run ``call(task, first_token)`` for every task; results keep task order.

    ``call`` should ``first_token.set()`` when its response starts streaming.
    If it never does, the event is set when the call returns.
    """
    items = list(tasks)
    if not items:
        return []
    results: list[Any] = [None] * len(items)

    def run(i: int, ev: threading.Event) -> None:
        try:
            results[i] = call(items[i], ev)
        finally:
            ev.set()

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        start = 0
        futures = []
        if warm_first:
            first = threading.Event()
            futures.append(pool.submit(run, 0, first))
            first.wait()
            start = 1
        futures += [pool.submit(run, i, threading.Event()) for i in range(start, len(items))]
        for f in futures:
            f.result()
    return results
