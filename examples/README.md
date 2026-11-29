# Examples

## `toy_harness`: the whole benchmark, offline, in seconds

[`toy_harness/harness.py`](toy_harness/harness.py) is a small but real agent loop: tools, a session store, tool execution, subagents, compaction. It comes with a cachebench adapter. It runs against cachebench's **simulated provider**, which reproduces Anthropic-style prefix caching (breakpoints, lookback window, TTL, minimum size, native tool changes) and uses a scripted model in place of the LLM. No API keys are needed.

The harness has four caching strategies, chosen by the variant name:

| Strategy | What it does |
|---|---|
| `baseline` | The correctness reference: every capability change rebuilds the request. Always correct, often expensive. |
| `naive` | Common real-world mistakes: a timestamp in the system prompt, tool lists rewritten in place, agent and skill lists inside tool descriptions, session rebuilds that don't reproduce the exact bytes, and subagent tasks inside the subagent system prompt. |
| `notes` | Keeps the prefix stable, but announces removed tools with a note at the end of the conversation. This is the quality trap. |
| `stableprefix` | Uses the [stableprefix](../stableprefix/) library: exact session store, capability ledger (native tool changes where supported), layout check. |

### Run it

From the repository root:

```bash
pip install -e ./stableprefix -e ./cachebench

cachebench run --adapter examples.toy_harness.harness:factory \
  --scenarios cachebench/scenarios \
  --variants baseline naive notes stableprefix \
  --runs 5 --fuzz 6 --clock sim \
  --target anthropic/anthropic-api/claude-opus-5-5 \
  --out runs/

cachebench score runs/          # writes runs/report.md and runs/report.json
```

### What you get

Selected rows from a real run (5 runs per scenario, 6 fuzzed variants each). `cost×` is input cost relative to caching off, so lower is better:

| scenario | variant | cost× | reads/write | success | Δ success vs baseline | stale-tool calls | verdict |
|---|---|---|---|---|---|---|---|
| tools.remove | baseline | 0.58 | 1.4 | 100% | — | 0% | reference |
| tools.remove | naive | 0.58 | 1.4 | 100% | +0 pts | 0% | WARN |
| tools.remove | notes | 0.34 | 3.9 | 80% | −20 pts | 20% | **FAIL (quality)** |
| tools.remove | stableprefix | 0.36 | 3.5 | 100% | +0 pts | 0% | PASS |
| tools.churn | baseline | 0.84 | 0.6 | 100% | — | 0% | reference |
| tools.churn | notes | 0.22 | 8.7 | 67.5% | −31 pts | 38% | **FAIL (quality)** |
| tools.churn | stableprefix | 0.25 | 6.6 | 100% | +0 pts | 0% | PASS |
| subagents.fanout | naive | 0.78 | 0.7 | 100% | +0 pts | 0% | PASS (85% of writes wasted) |
| subagents.fanout | stableprefix | 0.29 | 5.3 | 100% | +0 pts | 0% | PASS |
| layout.volatile | naive | 0.74 | 0.8 | — | — | 0% | WARN |
| layout.volatile | stableprefix | 0.27 | 5.7 | — | — | 0% | PASS |

Cost–quality frontier across all 15 scenarios:

| strategy | mean cost× | mean success | non-dominated |
|---|---|---|---|
| naive | 0.53 | 100% | no |
| notes | 0.35 | 94.4% | no |
| stableprefix | 0.34 | 100% | **yes** |

How to read this:

- **`notes` is cheap but wrong.** It keeps the cache, but the model keeps calling tools it was told were removed. A cost dashboard would call it the best strategy, and cachebench fails it.
- **`baseline` and `naive` are correct but expensive** on tool changes, because every change rewrites the start of the request.
- **`stableprefix` gets `notes`-level cost with `baseline`-level quality** by using native tool changes, rebuilding on removals when there's no native support, and doing deferred work only when the cache is already cold.
- **`naive` shows the other classic mistakes:** a timestamp in the system prompt (`layout.volatile`), subagents that each pay for their own prefix (`subagents.fanout`, where 85% of cache writes are never read), and inexact rebuilds (`store.rebuild`, flagged as rebuild drift).

These numbers come from a **simulated** provider and a **scripted** model. They show the mechanics, not real-world magnitudes. To measure a real harness, write an adapter for it and run against a real provider with `--clock real`.

### Regression check

```bash
cachebench run ... --variants candidate --out runs/v1/     # last accepted version
# ... change your harness ...
cachebench run ... --variants candidate --out runs/v2/
cachebench check --candidate runs/v2/ --previous runs/v1/  # exits 1 on regression
```

The end-to-end test [`tests/test_end_to_end.py`](../tests/test_end_to_end.py) does exactly this. It swaps the `stableprefix` strategy for `naive`, and the check reports a **new cache-break source**.
