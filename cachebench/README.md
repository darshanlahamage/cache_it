# cachebench

**A benchmark and method for evaluating prompt caching in AI agent harnesses, scoring cost and quality together.**

> **Status: v0.1, implemented.** This document and [METHOD.md](METHOD.md) define the benchmark, and `src/cachebench` implements it. The method is still a draft: feedback is welcome before it is frozen.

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

Today every team answers these questions with ad-hoc scripts, if at all. Research papers each build their own setup, and they rarely cover real agent events like tool changes, session rebuilds or subagent fan-out.

cachebench aims to be the **reference method**: a fixed set of realistic scenarios, precise metric definitions, and a pass/fail rule that requires **both** lower cost **and** no loss of quality.

## What it measures

```mermaid
flowchart LR
  subgraph COST["Cache scorecard"]
    C1["Cost multiplier"]
    C2["Cache kept per event"]
    C3["Reads per write"]
    C4["Break causes"]
  end
  subgraph QUAL["Quality scorecard"]
    Q1["Task success"]
    Q2["Correct tool chosen"]
    Q3["Calls to unavailable tools"]
    Q4["Invalid tool calls"]
  end
  COST --> V["Verdict"]
  QUAL --> V
  BASE["Baseline run:<br/>full rebuild every turn"] --> V

  classDef problem fill:#FAECE7,stroke:#D85A30,color:#712B13
  classDef req fill:#E6F1FB,stroke:#378ADD,color:#0C447C
  classDef part fill:#EEEDFE,stroke:#7F77DD,color:#3C3489
  classDef good fill:#E1F5EE,stroke:#1D9E75,color:#085041
  classDef neutral fill:#F1EFE8,stroke:#888780,color:#2C2C2A
  classDef decide fill:#FAEEDA,stroke:#BA7517,color:#633806
  classDef costly fill:#FCEBEB,stroke:#E24B4A,color:#791F1F
  class C1,C2,C3,C4 req
  class Q1,Q2,Q3,Q4 part
  class V good
  class BASE neutral
  style COST fill:#F7FAFE,stroke:#85B7EB,color:#0C447C
  style QUAL fill:#F8F7FE,stroke:#AFA9EC,color:#3C3489
```

Every result is reported as a pair, cost and quality, against a **baseline** run of the same harness that rebuilds the full request on every turn. The baseline is always correct and always expensive, so it is the quality reference. Exact formulas are in [METHOD.md](METHOD.md).

## How it works

```mermaid
flowchart LR
  S["Scenario<br/>(YAML event script)"] --> A["Adapter<br/>(3 methods)"]
  A --> H["Your harness<br/>(unchanged)"]
  H --> P["Provider API"]
  H --> L["Run log<br/>(requests + usage)"]
  L --> CS["Cache scorecard"]
  L --> QS["Quality scorecard"]
  CS --> V["Verdict + report"]
  QS --> V

  classDef problem fill:#FAECE7,stroke:#D85A30,color:#712B13
  classDef req fill:#E6F1FB,stroke:#378ADD,color:#0C447C
  classDef part fill:#EEEDFE,stroke:#7F77DD,color:#3C3489
  classDef good fill:#E1F5EE,stroke:#1D9E75,color:#085041
  classDef neutral fill:#F1EFE8,stroke:#888780,color:#2C2C2A
  classDef decide fill:#FAEEDA,stroke:#BA7517,color:#633806
  classDef costly fill:#FCEBEB,stroke:#E24B4A,color:#791F1F
  class S,A,CS,QS part
  class H,L neutral
  class P req
  class V good
```

1. A **scenario** is a script of user turns and **events**: a tool added, an MCP server connected, the hot session cache evicted, an idle gap longer than the cache TTL, a compaction, and so on.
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

## Scenario catalogue (v0)

| ID | Events exercised | What it tests |
|---|---|---|
| `baseline.steady` | none | Steady multi-turn session. Calibrates the harness's normal cache behaviour. |
| `layout.volatile` | none | Detects volatile values (dates, IDs) leaking into the cached prefix between identical turns |
| `tools.add` | `tool_added` | Adding a tool mid-session: cache kept, and is the new tool used correctly? |
| `tools.remove` | `tool_removed` | Removing a tool: cache behaviour, and does the agent still try to call it? |
| `tools.permission` | `permission_downgrade` | Same as `tools.remove`, but a call to the removed tool is a hard failure |
| `tools.churn` | many add/remove events | Accumulated changes: when does quality start to drop? Used to set rebuild thresholds. |
| `mcp.connect` | `mcp_connected` | Adding tools that were unknown at session start |
| `skills.load` | `skill_loaded` | Skill list changes |
| `subagents.registry` | `subagent_registered` | Changes to the available-agents list (often hidden inside a tool description) |
| `subagents.fanout` | `subagent_fanout` | Cold-start cost of parallel subagents; does the harness warm the cache first? |
| `store.rebuild` | `hot_cache_evicted`, `pod_switch` | Does a rebuilt session produce byte-identical requests? |
| `ttl.idle` | `idle` (below and above TTL) | Expiry behaviour, keepalive policy, and rebase-point handling |
| `compaction.long` | `compaction` | Cost of compaction against what it saves; quality after compaction |
| `failover.model` | `model_fallback` | Cost of failing over, and of failing back |
| `retry.exact` | `retry` | Does a retry resend identical bytes? |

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
    self.rec.record(request, response.model_dump(), session_id=self.sid)   # or install rec.httpx_hooks()
    return response
```

Before a request that **intentionally** rewrites the prefix (a planned rebuild, compaction, a model switch), call `setup.recorder.mark_rebase()`, so that miss is classified as planned rather than as an unexpected break. A complete adapter is in [`examples/toy_harness/harness.py`](../examples/toy_harness/harness.py).

### The simulated provider

`cachebench.sim.SimulatedAnthropic` reproduces Anthropic-style prefix caching: breakpoints, top-level automatic caching, the lookback window, per-tier TTLs refreshed on read, the minimum cacheable size, and native mid-conversation tool changes, which can be switched off to mimic surfaces that reject them. `ScriptedModel` stands in for the LLM: it picks tools by keyword and, with a configurable probability, ignores a text note saying a tool was removed. Use them to develop an adapter, to test a caching strategy offline, and in CI. They model the *mechanics* of caching, not any provider's exact token counts.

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

A report has one row per scenario:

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

Planned for the first release: cachebench results for several public harnesses and SDKs (for example LangGraph, Pydantic AI, OpenAI Agents SDK, Claude Agent SDK) on the v0 scenarios, across at least two providers. Each result will be published with the run logs, so others can re-score and verify them.

## Roadmap

- [x] Reference implementation: runner, recorder, scorecards, verdicts, report
- [x] v0 scenario set (15 scenarios) with fixtures
- [x] Event fuzzing, regression mode (`cachebench check`), production drift detection
- [x] Simulated provider for offline runs and CI
- [ ] Reference results for public harnesses (LangGraph, Pydantic AI, OpenAI Agents SDK, Claude Agent SDK) on real providers
- [ ] Optional LLM judge for open-ended tasks
- [ ] Freeze METHOD v0 after community feedback

## Related

- [METHOD.md](METHOD.md): exact metric definitions and verdict rules
- [Design guide](../docs/design-guide.md): how to design a harness cache system
- [stableprefix](../stableprefix/): a reference implementation that cachebench can score
