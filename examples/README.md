# Examples

## `toy_harness`: the whole benchmark, offline, in seconds

[`toy_harness/harness.py`](toy_harness/harness.py) is a small but real agent loop: tools, a session store, tool execution, subagents, compaction, memory, context trimming, regions and tenants. It comes with a cachebench adapter. It runs against cachebench's **simulated provider**, which reproduces Anthropic-style prefix caching (breakpoints, lookback window, TTLs, minimum size, request settings in the prefix, native tool changes; one cache per region) and uses a scripted model in place of the LLM. No API keys are needed.

The harness has four caching strategies, chosen by the variant name:

| Strategy | What it does |
|---|---|
| `baseline` | The correctness reference: anything that changes the prompt rebuilds it. Always correct, often expensive. |
| `naive` | Common real-world mistakes, one per source: a timestamp in the system prompt; tool lists rewritten in place; agent and skill lists inside tool descriptions; memory and the tenant name in the system prompt; `tool_choice` forced per turn; a sliding context window; inexact session rebuilds; one fixed TTL; round-robin across regions; one breakpoint on the last block; subagent tasks inside the subagent system prompt. |
| `notes` | Like `stableprefix`, but announces removed tools with a note at the end of the conversation. This is the quality trap. |
| `stableprefix` | Uses the [stableprefix](../stableprefix/) library: layout planner with scoped segments and anchor breakpoints, per-turn context in the turn, settings guard with text hints, batched context trimming, capability ledger, exact session store, TTL advisor, sticky routing, layout check. |

### Run it

From the repository root:

```bash
pip install -e ./stableprefix -e ./cachebench

cachebench run --adapter examples.toy_harness.harness:factory \
  --scenarios cachebench/scenarios \
  --variants baseline naive notes stableprefix \
  --runs 5 --clock sim \
  --target anthropic/anthropic-api/claude-opus-5-5 \
  --out runs/

cachebench score runs/ --out runs/     # writes runs/report.md and runs/report.json
```

Add `--fuzz 6` to also run fuzzed variants of each scenario (shuffled events, idle gaps near the TTL) and get a robustness score.

### What you get

By source of cache misses (5 runs per scenario). Each cell is the mean cost multiplier (input cost relative to caching off; lower is better) and how many of that source's scenarios pass:

| source | naive | notes | stableprefix |
|---|---|---|---|
| layout | 0.42 · 1/2 | 0.20 · 2/2 | 0.20 · 2/2 |
| dynamic context | 0.36 · 0/1 | 0.17 · 1/1 | 0.17 · 1/1 |
| request settings | 0.18 · 1/1 | 0.15 · 1/1 | 0.15 · 1/1 |
| capabilities | 0.55 · 0/7 | 0.32 · **4/7** | 0.29 · 7/7 |
| context management | 0.27 · 2/2 | 0.16 · 2/2 | 0.16 · 2/2 |
| session state | 0.22 · 1/2 | 0.21 · 2/2 | 0.21 · 2/2 |
| lifetime | 0.71 · 1/3 | 0.36 · 3/3 | 0.36 · 3/3 |
| routing | 0.70 · 1/2 | 0.29 · 2/2 | 0.29 · 2/2 |
| breakpoints | 0.22 · 1/1 | 0.18 · 1/1 | 0.18 · 1/1 |
| sharing | 0.36 · 1/1 | 0.18 · 1/1 | 0.18 · 1/1 |

Selected scenarios (cost× / task success):

| scenario | baseline | naive | notes | stableprefix |
|---|---|---|---|---|
| `routing.regions` | 0.21 / 100% | **1.04** / 100% FAIL (cost) | 0.21 / 100% | 0.21 / 100% |
| `context.window` | 0.20 / 100% | 0.41 / 100% | 0.20 / 100% | 0.20 / 100% |
| `memory.update` | 0.36 / 100% | 0.36 / 100% WARN | 0.17 / 100% | 0.17 / 100% |
| `sharing.tenants` | 0.36 / 100% | 0.36 / 100% | 0.18 / 100% | 0.18 / 100% |
| `ttl.gaps` | 0.73 | 0.73 WARN | 0.35 | 0.35 |
| `subagents.fanout` | 0.25 / 100% | 0.75 / 100% (85% of writes never read) | 0.25 / 100% | 0.25 / 100% |
| `tools.remove` | 0.55 / 100% | 0.55 / 100% WARN | 0.28 / **80%** FAIL (quality) | 0.31 / 100% |
| `tools.churn` | 0.76 / 100% | 0.76 / 100% WARN | 0.15 / **68%** FAIL (quality) | 0.17 / 100% |

Cost–quality frontier across all 22 scenarios:

| strategy | mean cost× | mean success | non-dominated |
|---|---|---|---|
| naive | 0.47 | 100% | no |
| notes | 0.26 | 96.0% | no |
| stableprefix | 0.25 | 100% | **yes** |

How to read this:

- **No single fix covers it.** `naive` makes one mistake per source, and each one shows up in its own row. Fixing only tool changes would leave layout, memory, routing, TTL and sharing misses in place.
- **Routing can cost more than caching off.** Round-robin over three regions with a couple of minutes between turns means each region sees the session again only after its cache expired: `routing.regions` costs 1.04× the uncached price.
- **`notes` is cheap but wrong.** It keeps the cache on tool removals, but the model keeps calling tools it was told were removed. A cost dashboard would call it the best strategy, and cachebench fails it.
- **Some fixes are small, some are large.** Request settings (`params.tool_choice`) and breakpoint placement save a little in these scenarios; memory, sharing, TTL choice and routing roughly halve the cost or better.
- **Some scenarios show no difference, on purpose.** `compaction.long` and `failover.model` are planned misses for every strategy; they check that nothing *else* breaks.

These numbers come from a **simulated** provider and a **scripted** model. They show the mechanics, not real-world magnitudes. In particular, the scripted model always follows text hints and reads memory from anywhere in the prompt; real models need to be measured. To measure a real harness, write an adapter for it and run against a real provider with `--clock real`.

### Regression check

```bash
cachebench run ... --variants candidate --out runs/v1/     # last accepted version
# ... change your harness ...
cachebench run ... --variants candidate --out runs/v2/
cachebench check --candidate runs/v2/ --previous runs/v1/  # exits 1 on regression
```

The end-to-end test [`tests/test_end_to_end.py`](../tests/test_end_to_end.py) does exactly this. It swaps the `stableprefix` strategy for `naive`, and the check reports a **new cache-break source**.
