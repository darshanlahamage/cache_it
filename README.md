# cache_it

**Prompt caching for AI agent harnesses: a benchmark, a reference library, and a design guide.**

> **Status: alpha (v0.2).** Both packages are implemented and tested (75 tests, Python 3.10–3.13), and the whole benchmark runs offline against a simulated provider. Results against real providers and real harnesses are the next milestone. Provider behaviour described here is as of **November 2026**. Providers change these rules often, so check the [support matrix](support-matrix/) and the linked provider docs before relying on a specific number.

---

## The problem

Every major LLM provider (Anthropic, OpenAI, Google, AWS Bedrock, and self-hosted engines like vLLM) caches the **beginning** of your request so it doesn't have to recompute it on the next call. A cache hit is much cheaper and faster. On Anthropic, for example, a cached read costs about a tenth of normal input.

The catch is that the cache only matches if the beginning of the request is **byte-for-byte identical** to a previous one. Change one character near the start and everything after that point is recomputed and billed at full price, plus a cache-write premium on some providers.

An agent harness builds that request from many moving parts: tool definitions, MCP servers, skills and subagents; a system prompt with shared, per-customer and per-session parts; request settings like `tool_choice` and thinking; saved conversation history; memory, dates and retrieved context. Any of them can change the bytes without anyone noticing. And some misses have nothing to do with the bytes at all: the cache expired during a pause, the request went to another region, a breakpoint was too far from the last cache entry. **When the cache breaks, there is no error.** The bill just goes up.

The obvious fixes have a second trap. Some ways of keeping the cache intact make the model *worse*: leaving a removed tool at the top with a note saying "this tool is gone", keeping stale memory in the system prompt, or truncating history the model still needs. Saving money by quietly making the agent worse is not a fix.

So a harness team has to solve two things at once:

1. **Keep the request prefix stable** across everything a real agent does.
2. **Prove it didn't hurt the agent's quality** while doing so.

This project gives you tools and guidance for both.

## What breaks the cache

<p align="center"><img src="docs/diagrams/png/what-breaks-the-cache.png" width="900" alt="Where the prompt cache breaks: causes that change each part of the request, and causes outside the request bytes"></p>

A change at any position invalidates the cache **for that position and everything to its right**. So the question for every piece of content is: how often does it change, and does it sit before or after things that change less often?

The project treats these as ten sources, each with its own fix, library part and benchmark scenarios:

| Source | What goes wrong | The fix, in one line | Library part | Scenarios |
|---|---|---|---|---|
| **Layout** | Dates, IDs or unsorted JSON in the stable part | Stable content first, volatile content last, canonical bytes | `layout`, `check` | `baseline.steady`, `layout.volatile` |
| **Dynamic context** | Memory, preferences or modes rewritten in the system prompt | Put per-turn context in the new turn, and keep it in history | `layout.turn_message` | `memory.update` |
| **Request settings** | `tool_choice`, thinking or effort changed per turn | Decide once per session, or express a one-off as text | `params` | `params.tool_choice` |
| **Capabilities** | Tool, MCP, skill or subagent added or removed at the top | Native mid-conversation changes, or a rebuild; never a stale tool left visible | `ledger` | `tools.*`, `mcp.connect`, `skills.load`, `subagents.registry` |
| **Context management** | Sliding window or per-turn trimming rewrites old history | Trim in batches between two watermarks; trim when the cache is cold anyway | `context` | `context.window`, `compaction.long` |
| **Session state** | Rebuild from storage produces different bytes | Store rendered blocks with a hash chain and verify before sending | `store` | `store.rebuild`, `retry.exact` |
| **Lifetime** | Pauses longer than the TTL; parallel requests before the first write | Choose the TTL from real pauses; warm one request, then fan out | `warmth` | `ttl.idle`, `ttl.gaps`, `subagents.fanout` |
| **Routing** | One conversation spread across regions, accounts or models | Sticky routing per session; fail back while the old cache is warm | `routing` | `routing.regions`, `failover.model` |
| **Breakpoints** | A turn adds more blocks than the lookback window | An extra breakpoint where the last request ended | `layout` | `breakpoints.lookback` |
| **Sharing** | Per-tenant text before shared text, so nothing is shared | Shared segments first, tenant segments after | `layout` | `sharing.tenants` |

The [design guide](docs/design-guide.md) explains each one in depth.

## What's in this repository

| Part | What it is | Who it's for |
|---|---|---|
| [**cachebench**](cachebench/) | A benchmark and method for evaluating caching in any harness, scoring **cost and quality together**. | Anyone who builds or operates an agent harness. **Start here.** |
| [**stableprefix**](stableprefix/) | A small reference library with one independent part per source above: layout planner, settings guard, context manager, capability ledger, exact session store, TTL advisor, sticky routing, layout check and cache tracker. No required dependencies. | Harness builders who want a ready-made fix rather than writing their own. |
| [**Design guide**](docs/design-guide.md) | How to design the full cache system for a harness: provider cache, hot session cache, durable log, tool-result caches, fallbacks, multi-tenancy, and observability. | Architects and engineers designing or reviewing a harness. |
| [**Support matrix**](support-matrix/) | A JSON file of which provider, surface and model supports which caching feature, with sources and dates. | Library and gateway authors, and anyone porting across providers. |

### How the pieces fit together

<p align="center"><img src="docs/diagrams/png/how-the-pieces-fit.png" width="900" alt="How the design guide, support matrix, stableprefix and cachebench relate to your harness"></p>

- The **design guide** tells you what to build.
- **cachebench** tells you whether what you built works, whether you used `stableprefix` or not.
- **stableprefix** is one way to build it, and cachebench scores it like any other harness.
- The **support matrix** is shared data used by both.

`cachebench` does not depend on `stableprefix`. You can use either one alone.

## Principles

These shape every decision in the project.

1. **The cache never wins over correctness.** If keeping the cache intact would leave the model with contradictory or stale information, we pay the cache miss.
2. **Cost and quality are always reported together.** A strategy that saves money but increases wrong tool calls is a failure, not a trade-off to hide.
3. **Low dependency.** Nothing sits in your request path unless you choose to put it there. The benchmark needs only a tiny adapter. The library's parts can be adopted one at a time.
4. **Provider-specific where providers differ.** TTLs, breakpoints, minimum sizes and isolation rules really are different across providers. We describe each one honestly instead of hiding them behind a common API that pretends they're the same.
5. **Measure, don't assume.** Thresholds like "rebuild after N tool changes" come from benchmark runs, not intuition.

## Quick start

Run the full benchmark offline against the example harness. This takes a few seconds and needs no API keys:

```bash
git clone https://github.com/darshanlahamage/cache_it && cd cache_it
pip install -e ./stableprefix -e ./cachebench

cachebench run --adapter examples.toy_harness.harness:factory \
  --scenarios cachebench/scenarios --variants baseline naive notes stableprefix \
  --runs 5 --clock sim --target anthropic/anthropic-api/claude-opus-5-5 --out runs/
cachebench score runs/
```

The report shows, scenario by scenario and source by source, which caching strategy saves money **without** hurting the agent. See [examples/](examples/) for the results and how to read them.

To evaluate **your** harness, write a three-method adapter ([cachebench](cachebench/README.md#writing-an-adapter)) and run against your real provider with `--clock real`.

## Repository layout

```text
cache_it/
├── README.md                  ← you are here
├── docs/
│   └── design-guide.md        ← how to design a harness cache system
├── cachebench/                ← the benchmark (pip install -e ./cachebench)
│   ├── README.md              ← concepts, scenarios, adapter, CLI
│   ├── METHOD.md              ← exact metric formulas and pass/fail rules
│   ├── scenarios/             ← 22 scenarios covering all ten sources + fixtures
│   ├── src/cachebench/        ← runner, recorder, metrics, verdicts, simulator, CLI
│   └── tests/
├── stableprefix/              ← the reference library (pip install -e ./stableprefix)
│   ├── README.md
│   ├── src/stableprefix/      ← layout, params, context, ledger, store, warmth, routing, check, track
│   └── tests/
├── support-matrix/
│   ├── matrix.json, schema.json
│   └── probes/probe.py        ← verify entries against live APIs
├── examples/toy_harness/      ← a harness with 4 caching strategies + adapter
├── tests/                     ← end-to-end tests
└── scripts/sync_shared.py     ← keeps shared code/data copies in sync
```

## Where to start

- **You run a harness and want to know if your caching works:** read [cachebench](cachebench/README.md), then [METHOD.md](cachebench/METHOD.md).
- **You are designing a harness:** read the [design guide](docs/design-guide.md) end to end. It's long, so each section stands on its own.
- **You want a drop-in fix for a specific problem** (layout, settings, trimming, tool changes, session rebuilds, TTL, routing): read [stableprefix](stableprefix/README.md).

## Contributing

Contributions are especially welcome in three areas:

- **Support matrix entries and probe results** for surfaces and models we don't have access to.
- **Scenarios** that reproduce cache breaks you've seen in production.
- **Reference results** from running cachebench on public harnesses.

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
