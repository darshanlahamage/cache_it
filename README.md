# harness-cache

**Prompt caching for AI agent harnesses: a benchmark, a reference library, and a design guide.**

> **Status: design stage.** This repository currently holds the specifications and the design guide. The code for `cachebench` and `stableprefix` is being built against these specs. Provider behaviour described here is as of **November 2026**. Providers change these rules often, so check the [support matrix](support-matrix/) and the linked provider docs before relying on a specific number.

---

## The problem

Every major LLM provider (Anthropic, OpenAI, Google, AWS Bedrock, and self-hosted engines like vLLM) caches the **beginning** of your request so it doesn't have to recompute it on the next call. A cache hit is much cheaper and faster. On Anthropic, for example, a cached read costs about a tenth of normal input.

The catch is that the cache only matches if the beginning of the request is **byte-for-byte identical** to a previous one. Change one character near the start and everything after that point is recomputed and billed at full price, plus a cache-write premium on some providers.

An agent harness builds that request from many moving parts: tool definitions, MCP servers, skills, subagents, a system prompt, saved conversation history, and compaction output. Any of them can change the bytes without anyone noticing. **When the cache breaks, there is no error.** The bill just goes up.

The obvious fixes have a second trap. Some ways of keeping the cache intact make the model *worse*. One example is leaving a removed tool's definition at the top and adding a note saying "this tool is gone". Saving money by quietly increasing wrong tool calls is not a fix.

So a harness team has to solve two things at once:

1. **Keep the request prefix stable** across everything a real agent does.
2. **Prove it didn't hurt the agent's quality** while doing so.

This project gives you tools and guidance for both.

## What breaks the cache

```mermaid
flowchart TB
  A["Tool, MCP server, skill or<br/>subagent added or removed"]
  B["Changing value in the prompt<br/>(timestamp, request ID)"]
  C["Session rebuilt from storage<br/>with slightly different bytes"]
  D["Compaction or context editing<br/>rewrites old history"]
  subgraph REQ["Request sent on every turn: cached from left to right"]
    T["1 · Tools"]
    S["2 · System prompt"]
    H["3 · History"]
    N["4 · New turn"]
  end
  A -. breaks .-> T
  B -. breaks .-> S
  C -. breaks .-> H
  D -. breaks .-> H
```

A change at any position invalidates the cache **for that position and everything to its right**. Tools come first, so adding one tool mid-session throws away the cached system prompt and the entire conversation.

## What's in this repository

| Part | What it is | Who it's for |
|---|---|---|
| [**cachebench**](cachebench/) | A benchmark and method for evaluating caching in any harness, scoring **cost and quality together**. | Anyone who builds or operates an agent harness. **Start here.** |
| [**stableprefix**](stableprefix/) | A small reference library that keeps request prefixes stable: an exact-bytes session store, safe tool/skill/subagent changes, a layout check, and a per-request cache report. | Harness builders who want a ready-made fix rather than writing their own. |
| [**Design guide**](docs/design-guide.md) | How to design the full cache system for a harness: provider cache, hot session cache, durable log, tool-result caches, fallbacks, multi-tenancy, and observability. | Architects and engineers designing or reviewing a harness. |
| [**Support matrix**](support-matrix/) | A JSON file of which provider, surface and model supports which caching feature, with sources and dates. | Library and gateway authors, and anyone porting across providers. |

### How the pieces fit together

```mermaid
flowchart TB
  G["Design guide<br/>(how to build it)"]
  M["Support matrix<br/>(what each provider supports)"]
  L["stableprefix<br/>(reference implementation)"]
  B["cachebench<br/>(how to measure it)"]
  YH["Your harness"]

  G --> YH
  M --> L
  M --> B
  L -. optional .-> YH
  B -->|"scores cost + quality"| YH
  B -->|"scores"| L
```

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

## Repository layout

```text
harness-cache/
├── README.md                 ← you are here
├── docs/
│   └── design-guide.md       ← how to design a harness cache system
├── cachebench/
│   ├── README.md             ← the benchmark: concepts, scenarios, adapter
│   ├── METHOD.md             ← exact metric formulas and pass/fail rules
│   └── scenarios/            ← example scenario scripts (YAML)
├── stableprefix/
│   └── README.md             ← the reference library
└── support-matrix/
    ├── README.md
    ├── schema.json
    └── matrix.json
```

## Where to start

- **You run a harness and want to know if your caching works:** read [cachebench](cachebench/README.md), then [METHOD.md](cachebench/METHOD.md).
- **You are designing a harness:** read the [design guide](docs/design-guide.md) end to end. It's long, so each section stands on its own.
- **You want a drop-in fix for a specific problem** (session rebuilds, tool changes): read [stableprefix](stableprefix/README.md).

## Contributing

Contributions are especially welcome in three areas:

- **Support matrix entries and probe results** for surfaces and models we don't have access to.
- **Scenarios** that reproduce cache breaks you've seen in production.
- **Reference results** from running cachebench on public harnesses.

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
