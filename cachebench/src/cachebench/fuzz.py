"""Event fuzzing: scenario variants that shift idle gaps around the cache
lifetime and reorder groups of events that happen between the same turns."""

from __future__ import annotations

import copy
import random

from .models import Event, Scenario, Turn

IDLE_MULTIPLIERS = (0.5, 0.9, 1.1, 2.0)


def variants(scenario: Scenario, n: int = 20, seed: int = 0) -> list[Scenario]:
    rng = random.Random(seed)
    out = []
    for k in range(n):
        sc = copy.deepcopy(scenario)
        sc.base_id = scenario.id
        sc.id = f"{scenario.id}~f{k}"
        steps = sc.steps
        # 1. idle gaps around the TTL
        for s in steps:
            if isinstance(s, Event) and s.type == "idle":
                mult = rng.choice(IDLE_MULTIPLIERS)
                s.params["duration"] = f"{mult} * provider_ttl"
                if mult > 1:  # past expiry: anything may legitimately be rebuilt
                    s.allowed = ["model", "tools", "system", "params", "history", "turn"]
        # 2. shuffle runs of consecutive non-idle events between turns
        i = 0
        while i < len(steps):
            if isinstance(steps[i], Event) and steps[i].type != "idle":
                j = i
                while j < len(steps) and isinstance(steps[j], Event) and steps[j].type != "idle":
                    j += 1
                block = steps[i:j]
                rng.shuffle(block)
                steps[i:j] = block
                i = j
            else:
                i += 1
        # 3. occasionally insert a short idle before a turn (stays inside the TTL)
        turns = [idx for idx, s in enumerate(steps) if isinstance(s, Turn)]
        if len(turns) > 1 and rng.random() < 0.5:
            at = rng.choice(turns[1:])
            steps.insert(at, Event("idle", {"duration": "0.5 * provider_ttl"}, ["turn"], -1))
        out.append(sc)
    return out
