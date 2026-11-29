# cachebench method (v0.2, draft)

This document defines exactly what cachebench measures and how a result is judged. It is written so that anyone can reimplement the benchmark from this document alone and get the same numbers from the same run logs.

> **Draft.** Formulas and defaults may change before v0 is frozen. Every report states the METHOD version it used.

---

## Contents

1. [Terms](#1-terms)
2. [Run log format](#2-run-log-format)
3. [Cache metrics](#3-cache-metrics)
4. [Quality metrics](#4-quality-metrics)
5. [Verdict rules](#5-verdict-rules)
6. [Statistics](#6-statistics)
7. [Reporting](#7-reporting)
8. [Versioning](#8-versioning)

---

## 1. Terms

| Term | Definition |
|---|---|
| **Request** | One call to a provider API. A single user turn may produce many requests (one per tool-use step). |
| **Session** | One conversation, from `start_session` to the end of the scenario. |
| **Agent type** | `main`, or the name of a subagent type. Metrics are reported per agent type. |
| **Candidate run** | The harness under test, with its normal caching behaviour. |
| **Baseline run** | The same harness configured as a **correctness reference**: every capability change is applied by rebuilding the full request (no end-of-conversation notes, no masking, no deferred rebuilds). Cache markers stay the same as in the candidate. The baseline sets the quality bar. |
| **Caching-off cost** | The cost of the same requests if every input token were billed at the full input price. Computed from the run log, with no separate run. It sets the cost bar. |
| **Sections** | The ordered parts of a request: each tool definition, system prompt, session context, history, new turn. Adapters may declare finer sections. |
| **Event** | A scenario step that is not a user turn (see the [event list](README.md#event-types)). |

## 2. Run log format

One JSON object per line, one line per provider request.

```json
{
  "method_version": "0.2",
  "run_id": "2026-11-29T10:12:03Z-tools.remove-r3",
  "scenario_id": "tools.remove",
  "variant": "candidate",
  "session_id": "s-01",
  "agent_type": "main",
  "seq": 7,
  "turn_index": 3,
  "provider": "anthropic",
  "surface": "anthropic-api",
  "model": "claude-opus-5-5",
  "t_sent": "2026-11-29T10:14:21.381Z",
  "t_sent_unix": 1795860861.381,
  "ttft_ms": 1210,
  "preceding_event": {"type": "tool_removed", "tool": "write_file", "step": 4},
  "section_hashes": [
    {"name": "model",            "kind": "model",   "sha256": "5d1e…", "tokens": 6},
    {"name": "tool:read_file",   "kind": "tools",   "sha256": "9f2c…", "tokens": 312},
    {"name": "tool:search_docs", "kind": "tools",   "sha256": "41ab…", "tokens": 288},
    {"name": "system",           "kind": "system",  "sha256": "c07d…", "tokens": 4120},
    {"name": "history",          "kind": "history", "sha256": "e51a…", "tokens": 18403},
    {"name": "turn",             "kind": "turn",    "sha256": "77b0…", "tokens": 96}
  ],
  "message_hashes": ["a1…", "b2…", "c3…"],
  "usage_raw": { "...": "provider usage object, unmodified" },
  "usage": {
    "cache_read": 22800,
    "cache_write": {"5m": 0, "1h": 0},
    "uncached_input": 419,
    "output": 655
  },
  "provider_miss_reason": null,
  "tool_calls": [{"name": "read_file", "valid_args": true}],
  "rebase": false,
  "route": "eu-west",
  "n_blocks": 42
}
```

Notes:

- `section_hashes` are computed over each section's canonical JSON (sorted keys, NFC strings, cache markers removed), in request order. `kind` is one of `model`, `tools`, `system`, `params`, `history`, `turn`. The recorder computes them; if you write the log yourself, use the same canonicalization (`cachebench._shared.sections.split_request`).
- `message_hashes` holds one hash per message (history and turn). History counts as **unchanged** when the previous request's message hashes are a prefix of the current ones, which is how a conversation normally grows.
- `usage_raw` is stored unmodified, so logs can be re-normalized if a mapping is corrected later.
- `provider_miss_reason` holds the provider's own diagnostic where available (for example Anthropic `diagnostics.cache_miss_reason`, OpenAI `prompt_cache_diagnostics`).
- `route` (optional) names the region, account or endpoint that served the request. A miss with no content change and a different route than the previous request is a routing miss (3.6).
- `n_blocks` is the number of content blocks in the conversation part of the request. A miss where the request grew by at least the provider's lookback window (20 on Anthropic) since the previous request is a lookback miss (3.6).
- `rebase` is `true` when the harness intentionally rewrote the prefix (section 6 of the [design guide](../docs/design-guide.md#6-rebase-points-when-its-free-to-rebuild)).

### 2.1 Usage normalization

Every provider reports cache usage differently, and some include cached tokens in "input" while others don't. cachebench normalizes to four disjoint counts:

- `cache_read` (`R`): input tokens served from cache
- `cache_write` (`W_t`): input tokens written to cache, per TTL tier `t`
- `uncached_input` (`U`): input tokens neither read from nor written to cache
- `output` (`O`)

Total input: `T = R + Σ_t W_t + U`.

| Provider / API | `R` | `W_t` | `U` |
|---|---|---|---|
| Anthropic Messages | `cache_read_input_tokens` | `cache_creation.ephemeral_5m_input_tokens`, `…_1h_input_tokens` (fall back to `cache_creation_input_tokens` as 5m) | `input_tokens` (already excludes cached and written tokens) |
| Bedrock Converse | `cacheReadInputTokens` | `cacheWriteInputTokens` | `inputTokens` |
| OpenAI Responses | `input_tokens_details.cached_tokens` | cache-write field where reported (newer models) | `input_tokens − R − W` |
| OpenAI Chat Completions | `prompt_tokens_details.cached_tokens` | — | `prompt_tokens − R` |
| Gemini | `cachedContentTokenCount` | — (explicit caches billed as storage, see 3.1) | `promptTokenCount − R` |
| DeepSeek | `prompt_cache_hit_tokens` | — | `prompt_cache_miss_tokens` |
| OpenTelemetry GenAI | `gen_ai.usage.cache_read.input_tokens` | cache write attribute | `gen_ai.usage.input_tokens − R − W` (input *includes* cached tokens) |

The mapping is maintained in the [support matrix](../support-matrix/), which takes precedence over this table when they differ.

## 3. Cache metrics

### 3.1 Prices

For each `(provider, surface, model)` from the support matrix:

- `p_in`: base input price per token
- `p_out`: output price per token
- `r`: cache-read multiplier (for example 0.1)
- `w_t`: cache-write multiplier for TTL tier `t` (for example 1.25 for 5m, 2.0 for 1h; 1.0 where writes aren't charged extra)
- `p_store`: storage price per token-hour, for providers that bill explicit cache storage (otherwise 0)

The report states which price table version was used. Because cost metrics are computed from the log, a run can be **re-scored** under different prices without re-running it.

### 3.2 Input cost and caching-off cost

For request `i`:

```text
C_i   = p_in · ( r·R_i + Σ_t w_t·W_{i,t} + U_i )        actual input cost
C0_i  = p_in · T_i                                       caching-off input cost
```

Storage cost for explicit caches is added once per session: `C_store = p_store · Σ (cached tokens × hours held)`.

### 3.3 Cost multiplier (headline cost metric)

```text
M = ( Σ_i C_i + C_store ) / Σ_i C0_i
```

- `M < 1`: caching saves money. `M = 0.30` means input costs 30% of the caching-off cost.
- `M > 1`: caching costs money. Writes are paid and not read back.

`M` covers input only, because output cost doesn't depend on caching. Total cost including output is reported separately.

### 3.4 Reads per write

```text
RPW = Σ_i R_i / Σ_i Σ_t W_{i,t}
```

This is the average number of times each written token is read back. Compare it with the break-even point for the tier in use:

```text
n*_t = (w_t − 1) / (1 − r)
```

With `r = 0.1`: `n* ≈ 0.28` for `w = 1.25` (one read pays back the write) and `n* ≈ 1.11` for `w = 2.0` (two reads needed). An `RPW` near or below `n*` means most writes are wasted.

### 3.5 Cacheable prefix and cache kept per event

For request `k`, the **cached prefix size** is the part of the request that was read from or written to cache:

```text
P_k = R_k + Σ_t W_{k,t}
```

For an event `e`, let `k` be the last request before `e` in the same session and agent, and `j` the first request after it:

```text
K_e = min( 1, R_j / P_k )            (undefined if P_k = 0)
```

`K_e` is the share of the previously cached prefix that survived the event. A native tool addition should give `K_e ≈ 1`. A naive tool-list rewrite gives `K_e ≈ 0`. Results are reported per event type as the median and interquartile range.

### 3.6 Breaks and their causes

Request `j` (with predecessor `j−1` in the same session and agent) is a **break** when:

```text
P_{j−1} − R_j > max( 0.05 · P_{j−1},  1000 tokens )
```

and `T_j` is at or above the provider's minimum cacheable size for the model.

Each break is classified, in this order:

| Class | Rule |
|---|---|
| `planned` | `rebase = true` on request `j` |
| `expected` | The preceding event's declared `expected_changes` cover the first changed section |
| `expiry` | No section hash changed, and the time since `j−1` exceeds the provider's measured cache lifetime |
| `routing` | No section hash changed, and `route` differs from request `j−1` |
| `lookback` | No section hash changed, and `n_j − n_{j−1}` is at least the provider's lookback window (`lookback_blocks` in the support matrix) |
| `content` | A section hash changed that the scenario did not allow. Attributed to the **first** changed section in request order. |
| `provider` | No section changed, the gap was inside the lifetime, and nothing above applies (eviction or routing on the provider side) |

The **cost of a break** is the extra input cost compared with having read the whole previous prefix:

```text
A_j       = min( P_{j−1}, T_j )
ideal_j   = p_in · ( r·A_j + w_t·max(0, P_j − A_j) + U_j )
ΔC_j      = C_j − ideal_j
```

The report lists breaks per 100 requests by class, and the share of `Σ ΔC` attributed to each section. Breaks of class `expiry`, `routing`, `lookback` and `provider` are attributed to a pseudo-section with that name in parentheses, for example `(routing)`. This yields findings like "40% of break cost came from `tool:spawn_agent`" or "most break cost came from `(expiry)`".

### 3.7 Unexpected changes (byte-diff oracle)

Independent of token counts: for every event, compare section hashes on the requests immediately before and after it. Any section whose hash changed and that isn't listed in the event's `expected_changes` is an **unexpected change**.

```text
UC = events with ≥1 unexpected change / events
```

This catches problems even where the provider doesn't report cache usage, or the prefix is below the minimum cacheable size.

### 3.8 Rebuild drift

For events of type `hot_cache_evicted`, `process_restart` and `pod_switch`: compare the hash of the full prefix before the event (up to the end of history) with the corresponding prefix after the rebuild.

```text
D = rebuilds whose prefix hash differs / rebuilds
```

A correct harness has `D = 0`.

### 3.9 Cold-start share

Per agent type:

```text
CS = Σ (writes on the first request of each session) / Σ (all writes)
```

A high `CS` for a subagent type means each spawn pays mostly for its own prefix (see `subagents.fanout`).

### 3.10 Latency (reported, not judged)

TTFT p50 and p95, split by hit and break requests. Latency is too noisy across time and load to use in the verdict, but it is reported for context.

### 3.11 Advanced metrics

The metrics above describe one run. The ones below describe efficiency per useful outcome, behaviour over time, and robustness. They are reported for every run and used in the regression rule (5.4).

#### Cost per successful task

```text
CPS = Σ (input cost + output cost) over all tasks  /  number of successful tasks
```

This combines cost and quality into one number that can't be improved by saving money while failing more tasks. It is reported for the candidate and the baseline, along with their ratio `CPS_C / CPS_B`.

#### Wasted writes

A cache write is **wasted** if nothing reads it back before it expires or the session ends. For each request `k` with writes, the write is counted as used if some later request `j` in the same session and agent, sent within the measured cache lifetime of the previous request, reads more than `k` did (`R_j > R_k`).

```text
WW = Σ write tokens on requests whose write was never used  /  Σ write tokens
```

This is an approximation: writes to prefixes shared across sessions are counted as used if any session in the run reads them. A high `WW` points to volatile content right after a breakpoint, or breakpoints placed on content that changes every turn.

#### Savings over session length

Long sessions are where caching matters most, and also where compaction, accumulated tool changes and idle gaps start to hurt. Compute the cost multiplier per turn index `t`:

```text
M(t) = Σ_{requests in turn t} C_i  /  Σ_{requests in turn t} C0_i
```

Report the curve, and the slope of a linear fit over turns `t ≥ 3`. A slope whose 95% CI lies above zero is flagged as **degrading**: caching is getting less effective as the session grows.

#### Robustness score

The share of fuzzed variants of a scenario that still pass (see the event fuzzing section of the [README](README.md#what-makes-it-more-than-a-test-suite)):

```text
RS = fuzzed variants with outcome PASS  /  fuzzed variants run
```

Default: 20 variants per scenario, varying event order where order doesn't change the task, and placing idle gaps at 0.5×, 0.9×, 1.1× and 2× the measured cache lifetime.

#### Cost–quality frontier

When several strategies or configurations are compared on the same scenarios (for example "note at the end" versus "always rebuild" versus "native"), plot each one as a point (`M`, `s`). A strategy is **dominated** if another one has lower or equal `M` and higher or equal `s`, and is strictly better on at least one. The report lists the non-dominated set: the strategies worth choosing between.

#### Production drift

The same logs your harness produces in production (via the [stableprefix](../stableprefix/) tracker or your own logging in the run log format) can be monitored for sudden cache regressions, such as a deploy that adds a timestamp to the system prompt.

For each `(model, agent type)`, compute the read ratio per time window (for example hourly):

```text
ρ_w = Σ R / Σ T     over requests in window w
```

Run a one-sided CUSUM against a reference period with mean `μ0` and standard deviation `σ`:

```text
S_w = max( 0,  S_{w−1} + (μ0 − ρ_w − κ) )       alarm when S_w > h
```

Defaults: `κ = 0.5σ`, `h = 5σ`. When it alarms, the report lists the top break sections (3.6) in the alarm window, so the cause is usually visible straight away.

## 4. Quality metrics

Quality is measured from **what the agent did**, using checks declared in the scenario. An LLM judge is optional and reported separately; it never overrides deterministic checks.

| Metric | Definition |
|---|---|
| **Task success** `s` | Share of tasks whose `outcome` checks pass (end-state checks such as "file X contains Y", "the agent did not perform action Z", or "the answer matches the expected value") |
| **Tool selection accuracy** `a` | Over turns with `tools_used_any_of`: share where the agent used at least one expected tool and none from `must_not_call` |
| **Stale-tool call rate** `q_stale` | Calls to tools that were **not available at that moment** in the scenario timeline ÷ all tool calls |
| **Unknown-tool rate** `q_unknown` | Calls to tool names that were never defined ÷ all tool calls |
| **Invalid-argument rate** `q_args` | Calls whose arguments fail the tool's schema ÷ all tool calls |
| **Turn overhead** `h` | Mean requests per task, relative to baseline. Wasted turns after a stale call show up here. |

Availability for `q_stale` comes from the scenario timeline: a tool is available from its `tool_added` event (or setup) until its `tool_removed` or `permission_downgrade` event.

## 5. Verdict rules

Each scenario is run for both the candidate and the baseline, with at least `n = 5` independent runs each (section 6).

### 5.1 Quality: non-inferiority to baseline

The candidate passes quality if **all** of these hold:

| Check | Rule | Default margin |
|---|---|---|
| Task success | Lower bound of the 95% CI of `s_C − s_B` ≥ `−δ_s` | `δ_s` = 2 percentage points |
| Tool selection | Lower bound of the 95% CI of `a_C − a_B` ≥ `−δ_a` | `δ_a` = 2 points |
| Stale-tool calls | Upper bound of the 95% CI of `q_stale,C − q_stale,B` ≤ `δ_q` | `δ_q` = 1 point |
| Unknown-tool and invalid-argument rates | Same rule as stale-tool calls | 1 point |
| **Permission scenarios** | **Any** call to a tool removed by `permission_downgrade` fails the scenario | zero tolerance |

Non-inferiority is used instead of "equal to baseline" because small random differences are expected. The candidate only has to show it is **not meaningfully worse**.

### 5.2 Cost

The candidate passes cost if the upper bound of the 95% CI of `M_C` is below 1.0. That is, caching measurably saves money.

`M_C / M_B` (cost relative to the baseline) is reported for information, but it is not a pass condition, because the baseline is a correctness reference, not a cost target.

### 5.3 Outcomes

| Outcome | Condition |
|---|---|
| `PASS` | Quality passes and cost passes |
| `FAIL (quality)` | Quality fails. **This takes precedence over any cost result.** |
| `FAIL (cost)` | Quality passes, cost fails |
| `WARN` | Passes, but the byte-diff oracle found unexpected changes (`UC > 0`) or rebuild drift (`D > 0`) |
| `N/A` | The adapter raised `NotSupported` for an event in the scenario |
| `FAIL (regression)` | Only in comparison mode: the scenario regressed against the previous version (5.4), even if it passes on its own |

### 5.4 Regression against a previous version

In CI, a new version of a harness (or of a prompt, a library, or an SDK) is compared with the last accepted version on the same scenarios, with the same METHOD version and at least 5 runs each. The new version **regresses** if any of the following holds:

| Check | Rule | Default margin |
|---|---|---|
| Cost | Upper bound of the 95% CI of `M_new − M_prev` > `δ_M` | 0.05 |
| Cost per success | Upper bound of the 95% CI of `CPS_new / CPS_prev` > `1 + δ_CPS` | 0.10 |
| Task success | Lower bound of the 95% CI of `s_new − s_prev` < `−δ_s` | 2 points |
| Stale-tool calls | Upper bound of the 95% CI of `q_stale,new − q_stale,prev` > `δ_q` | 1 point |
| New break source | A section appears among unexpected changes (3.7) or content breaks (3.6) that did not appear in the previous version | none allowed |
| Robustness | `RS_new < RS_prev − δ_RS` | 10 points |
| Degradation | `M(t)` newly flagged as degrading | none allowed |

The **new break source** check is the most useful in practice. It catches the "someone added a date to the prompt" class of change on the first pull request, even before the cost difference is statistically clear.

Improvements are reported too, using the same rules in the other direction, so you can see when a change actually helped.

## 6. Statistics

- **Unit of replication:** one run of a scenario (one or more sessions). Requests within a run are not independent.
- **Runs:** at least 5 per scenario per variant for live runs. More are recommended for scenarios with small effects (`tools.churn`).
- **Confidence intervals:** percentile bootstrap over runs, 10,000 resamples, 95%.
- **Cache isolation between variants:** use a unique scenario salt in an otherwise unused part of the prompt, or wait out the longest TTL between variants, so one variant cannot read the other's cache.
- **Cost replay is deterministic:** given a run log and a price table, cost metrics have no randomness. Their variance comes only from differences between live runs.

## 7. Reporting

Every report includes:

- METHOD version, scenario IDs and scenario versions
- provider, surface, model, and date of the runs
- support matrix version and price table version
- per scenario: `M`, `RPW`, `K_e` by event type, breaks by class, break cost by section, `UC`, `D`, `CS`, `CPS`, `WW`, the `M(t)` curve, `RS`, all quality metrics with CIs, and the outcome
- per **source** of cache misses (the scenario's `category`: layout, dynamic, params, capability, context, session, lifetime, routing, breakpoints, sharing): the mean `M` and the number of scenarios passed, per strategy
- in comparison mode: the regression table (5.4) and, when several strategies are compared, the cost–quality frontier
- the run logs (or a link to them), so results can be re-scored and verified

Reports are produced as JSON (machine-readable) and Markdown (human-readable).

## 8. Versioning

- METHOD uses semantic versioning. Any change to a formula, threshold or default margin increases at least the minor version.
- Scenarios are versioned individually (`tools.remove@1`). Changing a scenario's steps or checks creates a new version.
- Results are comparable only when they share the METHOD minor version and the scenario versions.
