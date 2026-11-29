# cachebench

**A benchmark and method for evaluating prompt caching in AI agent harnesses, scoring cost and quality together.**

> **Status: v0.2, implemented.** This document and [METHOD.md](METHOD.md) define the benchmark, and `src/cachebench` implements it. The method is still a draft: feedback is welcome before it is frozen.

## Install and run

```bash
pip install -e ./cachebench          # from the repository root; needs Python 3.10+

# offline demo against the simulated provider
cachebench run --adapter examples.toy_harness.harness:factory --scenarios cachebench/scenarios \
  --variants baseline stableprefix --runs 5 --clock sim \
  --target anthropic/anthropic-api/claude-opus-5-5 --out runs/
cachebench score runs/
```

| Command | What it does |
|---|---|
| `cachebench run` | Drives your adapter through scenarios and writes run logs (`runs/<variant>/<scenario>/run-N.jsonl`) and quality results |
| `cachebench score DIR` | Computes every metric, applies the verdict rules, writes `report.json` and `report.md`. `--strict` exits 1 on any failure. |
| `cachebench check --candidate DIR --previous DIR` | Regression check between two versions of your harness ([METHOD §5.4](METHOD.md#54-regression-against-a-previous-version)). Exits 1 on regression. |
| `cachebench drift LOG.jsonl` | Detects sudden cache read-ratio drops in production logs |

Useful `run` options: `--variants` (the candidate and the `baseline` reference, or several named strategies), `--fuzz N` (N fuzzed variants per scenario), `--only ID ...`, and `--clock real|sim`. With `real`, idle events actually wait, which is needed for live providers. `sim` is for the simulated provider.

---

## Why this exists

Every agent harness that uses a modern LLM depends on the provider's prompt cache for cost and latency. But there is no standard way to answer two basic questions:

1. **Is my harness actually getting value from the cache?** Hit rate alone doesn't tell you. A harness can show a high hit rate and still pay *more* than with caching off, because cache writes cost extra and some are never read. Published measurements include popular harnesses running at 124–125% of their uncached input cost with caching enabled.
2. **Did my cache optimization hurt the agent?** Many ways of protecting the cache change what the model sees, for example leaving a removed tool at the top of the prompt with a "this tool is gone" note at the end. That can save money while increasing wrong tool calls. Cost dashboards don't show this.

Today every team answers these questions with ad-hoc scripts, if at all. Research papers each build their own setup, and they rarely cover the events real agents go through: tool and MCP changes, memory updates, per-turn settings, context trimming, session rebuilds, pauses, multi-region routing, multi-tenant prompts, subagent fan-out.

cachebench aims to be the **reference method**: a fixed set of realistic scenarios, precise metric definitions, and a pass/fail rule that requires **both** lower cost **and** no loss of quality.

## What it measures

<p align="center"><img src="../docs/diagrams/png/cachebench-scorecards.png" width="900" alt="cachebench scores cost and quality together against a baseline to produce a verdict"></p>

Every result is reported as a pair, cost and quality, against a **baseline** run of the same harness that rebuilds the full request on every turn. The baseline is always correct and always expensive, so it is the quality reference. Exact formulas are in [METHOD.md](METHOD.md).

## How it works

<p align="center"><img src="../docs/diagrams/png/cachebench-flow.png" width="900" alt="How a cachebench run works, from scenario to verdict"></p>

1. A **scenario** is a script of user turns and **events**: a tool added, a memory update, the hot session cache evicted, an idle gap longer than the cache TTL, a region outage, a new tenant's session, and so on. Each scenario belongs to one **source** of cache misses (layout, dynamic context, settings, capabilities, context management, session state, lifetime, routing, breakpoints, sharing), so a report shows how a harness does on each source, not only on average.
2. The **adapter** is a small piece of code you write that lets cachebench drive your harness. It has three methods (below). Your harness code stays as it is.
3. cachebench records every request and response in a **run log**.
4. The log is scored on **cost** (mostly offline, from token counts) and **quality** (from what the agent actually did).
5. The **verdict** compares your harness against the baseline and its own previous runs.

## Core concepts

| Concept | Meaning |
|---|---|
| **Scenario** | A YAML script: initial setup (tools, prompts, fixtures), a sequence of turns and events, and the expected behaviour. |
| **Event** | Something that happens to a session between or during turns, which may affect the cache. See the event list below. |
| **Adapter** | Your glue code: start a session, apply an event, run a turn. |
| **Run log** | JSONL, one record per provider request: rendered request (or section hashes), normalized usage, timing, and the event that preceded it. |
| **Section hashes** | A hash of each part of the request (each tool, system prompt, session context, history), used to find what changed. |
| **Baseline** | The same harness with caching optimizations disabled and a full rebuild every turn. It is the quality reference. |
| **Expected changes** | For each event, which request sections are *allowed* to change. Anything else is flagged as an unexpected break. |
| **Source (category)** | Which of the ten sources of cache misses a scenario exercises. The report has a table per source. |
| **Route** | Optional label for the region, account or endpoint that served a request, so routing misses can be told apart. |

## Event types

| Event | What it simulates |
|---|---|
| `tool_added` / `tool_removed` / `tool_updated` | Tool set changes during a session |
| `mcp_connected` / `mcp_disconnected` | An MCP server appearing or disappearing mid-session |
| `skill_loaded` / `skill_unloaded` | On-demand skill loading |
| `subagent_registered` | A new subagent type becoming available |
| `subagent_fanout` | The agent spawning N subagents in parallel |
| `permission_downgrade` | Tools removed for permission or safety reasons |
| `idle` | A pause of a given length (to cross or stay inside a TTL) |
| `hot_cache_evicted` | The harness's own session cache (Redis or memory) loses the session and must rebuild |
| `process_restart` / `pod_switch` | The next turn is served by a fresh process or a different replica |
| `compaction` | Context compaction is triggered |
| `model_fallback` | The harness switches model or provider mid-session |
| `retry` | A request is retried after a transient failure |
| `memory_updated` | The user's saved memory or preferences change (`key`, `value`) |
| `files_attached` | The next user turn carries `count` attached parts (many content blocks) |
| `new_session` | A new conversation starts, optionally for another `tenant`, on the same deployment |
| `region_outage` / `region_restored` | A region or endpoint goes down or comes back (`"@home"` = the session's current one) |

Scenario `setup` can also set `memory`, `tenant`, `regions`, `context_budget` (tokens) and `tool_output_chars`; adapters read what applies to them. Turns may start with a slash command such as `/search …`, meaning the harness must use that tool for this step.

## Scenario catalogue

22 scenarios, at least one for each source of cache misses.

| Source | ID | Events exercised | What it tests |
|---|---|---|---|
| Layout | `baseline.steady` | none | Steady multi-turn session. Calibrates the harness's normal cache behaviour. |
| Layout | `layout.volatile` | `idle` | Volatile values (dates, IDs) leaking into the cached prefix between identical turns |
| Dynamic context | `memory.update` | `memory_updated` | Memory changes mid-session: cache kept, and does the agent use the latest value? |
| Settings | `params.tool_choice` | slash-command turns | Forcing a tool for one step without re-writing the conversation, and the tool is still used |
| Capabilities | `tools.add` | `tool_added` | Adding a tool mid-session: cache kept, and is the new tool used correctly? |
| Capabilities | `tools.remove` | `tool_removed` | Removing a tool: cache behaviour, and does the agent still try to call it? |
| Capabilities | `tools.permission` | `permission_downgrade` | Same as `tools.remove`, but a call to the removed tool is a hard failure |
| Capabilities | `tools.churn` | many add/remove events | Accumulated changes: when does quality start to drop? Used to set rebuild thresholds. |
| Capabilities | `mcp.connect` | `mcp_connected`, `mcp_disconnected` | Adding tools that were unknown at session start |
| Capabilities | `skills.load` | `skill_loaded` | Skill list changes |
| Capabilities | `subagents.registry` | `subagent_registered` | Changes to the available-agents list (often hidden inside a tool description) |
| Context | `context.window` | large tool outputs, small budget | Sliding window vs. batched trimming: how often is history rewritten? |
| Context | `compaction.long` | `compaction` | Cost of compaction against what it saves; quality after compaction |
| Session state | `store.rebuild` | `hot_cache_evicted`, `pod_switch` | Does a rebuilt session produce byte-identical requests? |
| Session state | `retry.exact` | `retry` | Does a retry resend identical bytes? |
| Lifetime | `ttl.idle` | `idle` (below and above TTL) | Expiry behaviour, keepalive policy, and rebase-point handling |
| Lifetime | `ttl.gaps` | `idle` (2–6× TTL) | Pauses longer than the default TTL: does the harness pick a longer TTL? |
| Lifetime | `subagents.fanout` | `subagent_fanout` | Cold-start cost of parallel subagents; does the harness warm the cache first? |
| Routing | `routing.regions` | `region_outage`, `region_restored`, `idle` | Sticky routing vs. load balancing across regions, and failing back |
| Routing | `failover.model` | `model_fallback` | Cost of failing over, and of failing back |
| Breakpoints | `breakpoints.lookback` | `files_attached` | A turn that adds more blocks than the lookback window |
| Sharing | `sharing.tenants` | `new_session` | Do new sessions for other tenants read the shared part of the prompt? |

Example scenario files are in [scenarios/](scenarios/).

## Writing an adapter

The adapter is the only code you write. It translates cachebench's commands into calls to your harness.

```python
from typing import Protocol
from cachebench import ScenarioSetup, Event, TurnResult


class HarnessAdapter(Protocol):
    def start_session(self, setup: ScenarioSetup) -> str:
        """Create a session with the scenario's tools, prompts and fixtures.
        Return a session ID."""

    def apply_event(self, session_id: str, event: Event) -> None:
        """Apply an event the way your harness would in production:
        add or remove a tool, evict the hot cache, restart, compact, and so on.
        Raise NotSupported for events your harness has no concept of."""

    def run_turn(self, session_id: str, user_message: str) -> TurnResult:
        """Run one user turn to completion, including all tool calls.
        Return the final answer and the tool calls the agent made."""
```

**Capturing requests.** cachebench needs to see what your harness actually sent. You can provide it in one of three ways:

1. **Recording transport (easiest).** Install cachebench's HTTP hook in the provider client you already use (for example, an `httpx` event hook). It records each request body and the response usage, with no other code changes.
2. **OpenTelemetry.** If your harness already emits GenAI spans, point cachebench at them. Token usage comes from the standard attributes. For break attribution you'll also need section hashes, which the recording transport computes for you.
3. **Your own JSONL.** Write the run log yourself in the documented format ([METHOD.md §2](METHOD.md#2-run-log-format)).

Events your harness doesn't support are reported as "not applicable", not as failures.

In code, the setup context passed to `start_session` carries everything the adapter needs:

```python
def start_session(self, setup):
    self.rec = setup.recorder            # route every provider call through it
    self.clock = setup.clock             # use for timestamps; idle events advance it
    tools, system = setup.tools, setup.system_prompt
    ...

def _call_provider(self, request):
    response = self.client.messages.create(**request)
    self.rec.record(request, response.model_dump(), session_id=self.sid,   # or install rec.httpx_hooks()
                    route=self.region)                                     # optional: which region served it
    return response
```

Before a request that **intentionally** rewrites the prefix (a planned rebuild, compaction, a model switch), call `setup.recorder.mark_rebase()`, so that miss is classified as planned rather than as an unexpected break. A complete adapter is in [`examples/toy_harness/harness.py`](../examples/toy_harness/harness.py).

### The simulated provider

`cachebench.sim.SimulatedAnthropic` reproduces Anthropic-style prefix caching: breakpoints, top-level automatic caching, the lookback window, per-tier TTLs refreshed on read, the minimum cacheable size, request settings in the prefix (`speed` before the system prompt; `tool_choice`, thinking, effort and image presence before the messages), and native mid-conversation tool changes, which can be switched off to mimic surfaces that reject them. Create one instance per region to simulate separate regional caches.

`ScriptedModel` stands in for the LLM: it picks tools by keyword, follows a forced `tool_choice` or a "Use the `X` tool for this step." line, answers "recall <key>" from the latest `key = value` it can see anywhere in the prompt, and, with a configurable probability, ignores a text note saying a tool was removed.

Use them to develop an adapter, to test a caching strategy offline, and in CI. They model the *mechanics* of caching, not any provider's exact token counts. Two assumptions are deliberately conservative: an entry serves only breakpoints asking for the same or a shorter TTL (so moving to a longer TTL costs a write), and every content block counts as one lookback position. And the scripted model follows text hints perfectly, which real models don't always do: measure that on your model.

## What makes it more than a test suite

**Cost replay without API calls.** Cost metrics are computed from the logged token counts and the [support matrix](../support-matrix/) prices. Once you have a run log, you can re-score it under different price assumptions, or compare TTL options, for free.

**Event fuzzing.** Beyond the fixed scenarios, cachebench can generate variants: shuffled event order, idle gaps placed just before and just after the TTL, rebuilds landing while the provider cache is still warm. These find cache breaks that hand-written tests miss.

**Byte-diff oracle.** For each event, the scenario declares which request sections may change. cachebench compares section hashes before and after every event and flags any unexpected change automatically. You don't have to write assertions about your own request layout.

**Repeated runs with confidence intervals.** Provider caching and latency are noisy. Every live scenario runs several times (default 5), and results are reported with bootstrap confidence intervals. A single run is never treated as proof.

**Quality checked against end state, not opinions.** Where possible, quality is judged from what happened (did the agent call the right tool, was the file written, did it avoid the removed tool), not by an LLM judge. An optional judge is available for open-ended tasks and is reported separately.

## Advanced metrics and regression testing

Beyond the core scorecards, cachebench reports metrics that matter once a harness is in production ([METHOD §3.11](METHOD.md#311-advanced-metrics)):

| Metric | Question it answers |
|---|---|
| **Cost per successful task** | What does one *successful* outcome cost? It can't be improved by failing cheaply. |
| **Wasted writes** | What share of cache writes is never read back? |
| **Savings over session length** | Does caching hold up in long sessions, or degrade as they grow? |
| **Robustness score** | Does the result survive shuffled events and idle gaps near the TTL? |
| **Cost–quality frontier** | Among several strategies, which ones aren't strictly worse than another? |
| **Production drift** | Did the cache read ratio drop suddenly in live traffic (for example after a deploy)? |

**Regression mode** compares a new version of your harness with the last accepted one and fails the build if cost, cost per success, quality, stale-tool calls or robustness got meaningfully worse, or if a **new source of cache breaks** appears ([METHOD §5.4](METHOD.md#54-regression-against-a-previous-version)):

```bash
cachebench run   --adapter my_harness:Adapter --out runs/v2/
cachebench check --candidate runs/v2/ --previous runs/v1/      # exits non-zero on regression
```

## Reading a report

A report has one row per scenario, then a table per **source** of cache misses (mean cost multiplier and scenarios passed, per strategy), then details: what broke, where, and what it cost. Breaks are classified as `planned`, `expected`, `content` (with the section that changed), `expiry`, `routing` (the request went to a different route), `lookback` (the request grew past the lookback window) or `provider` (nothing visible changed).

The main table looks like this:

```text
scenario            cost×   cache kept   reads/write   success Δ   stale-tool calls   verdict
baseline.steady     0.31      0.98          14.2         +0.0           0.0%            PASS
tools.add           0.34      0.97          12.8         −0.4           0.0%            PASS
tools.remove        0.33      0.97          12.9         −6.0           8.0%            FAIL (quality)
store.rebuild       1.12      0.04           0.6         +0.0           0.0%            FAIL (cost)
layout.volatile     1.24      0.00           0.0         +0.0           0.0%            FAIL (cost)
```

*Illustrative numbers. For real output from the simulated provider, see [examples/](../examples/README.md).*

How to read it:

- `cost×` is the cost multiplier: actual input cost divided by input cost with caching off. Below 1.0 means caching helps.
- `success Δ` is the task-success difference from the baseline, in percentage points.
- `tools.remove` here kept the cache but increased calls to a tool that had been removed, which is the "note at the end" trap. It fails on quality.
- `store.rebuild` shows a harness whose session rebuilds aren't byte-identical: every rebuild pays a fresh write.
- `layout.volatile` shows a changing value in the cached prefix.

The full pass/fail rules are in [METHOD.md §5](METHOD.md#5-verdict-rules).

## Dependencies

- Python 3.10+ and PyYAML (for scenario files)
- The SDK of each provider you test against (your adapter's concern, not cachebench's)
- Optional: `httpx` for the recording transport hook

There are no dependencies on any agent framework, and no dependency on [stableprefix](../stableprefix/).

## Reference results

Planned for the first release: cachebench results for several public harnesses and SDKs (for example LangGraph, Pydantic AI, OpenAI Agents SDK, Claude Agent SDK) on all scenarios, across at least two providers. Each result will be published with the run logs, so others can re-score and verify them.

## Roadmap

- [x] Reference implementation: runner, recorder, scorecards, verdicts, report
- [x] Scenario set covering all ten sources of cache misses (22 scenarios) with fixtures
- [x] Event fuzzing, regression mode (`cachebench check`), production drift detection
- [x] Simulated provider for offline runs and CI
- [ ] Reference results for public harnesses (LangGraph, Pydantic AI, OpenAI Agents SDK, Claude Agent SDK) on real providers
- [ ] Optional LLM judge for open-ended tasks
- [ ] Freeze METHOD v0 after community feedback

## Related

- [METHOD.md](METHOD.md): exact metric definitions and verdict rules
- [Design guide](../docs/design-guide.md): how to design a harness cache system
- [stableprefix](../stableprefix/): a reference implementation that cachebench can score
