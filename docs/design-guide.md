# Designing the cache system for an agent harness

A practical guide to every cache layer an agent harness touches, how they interact, and how to keep them fast, cheap and correct.

> Provider behaviour in this guide is as of **November 2026**. Numbers like TTLs, prices and minimum sizes change between model generations. Treat them as examples of the shape of the problem, and check the [support matrix](../support-matrix/) and provider docs for current values.

---

## Contents

1. [The big picture: caching is several layers, not one](#1-the-big-picture-caching-is-several-layers-not-one)
2. [Five ground rules](#2-five-ground-rules)
3. [Layer A: shaping requests for the provider cache](#3-layer-a-shaping-requests-for-the-provider-cache)
4. [Layers B and C: session storage and exact rebuilds](#4-layers-b-and-c-session-storage-and-exact-rebuilds)
5. [Capability changes: tools, MCP servers, skills, subagents](#5-capability-changes-tools-mcp-servers-skills-subagents)
6. [Rebase points: when it's free to rebuild](#6-rebase-points-when-its-free-to-rebuild)
7. [TTL choice and keeping a cache warm](#7-ttl-choice-and-keeping-a-cache-warm)
8. [Compaction and context editing](#8-compaction-and-context-editing)
9. [Subagents and parallel work](#9-subagents-and-parallel-work)
10. [Layers D to F: local caches you own](#10-layers-d-to-f-local-caches-you-own)
11. [Multi-provider setups, fallbacks and failure modes](#11-multi-provider-setups-fallbacks-and-failure-modes)
12. [Self-hosted models](#12-self-hosted-models)
13. [Security and multi-tenancy](#13-security-and-multi-tenancy)
14. [Observability](#14-observability)
15. [Design checklist](#15-design-checklist)
16. [Further reading](#16-further-reading)

---

## 1. The big picture: caching is several layers, not one

When people say "caching" in an LLM application they usually mean the provider's prompt cache. In an agent harness, that is only one of several caches. They are owned by different parties and fail in different ways, and they affect each other.

<p align="center"><img src="diagrams/png/cache-layers.png" width="900" alt="The six cache layers in an agent harness: five you own and the provider's prompt cache"></p>

| Layer | What it stores | Who controls it | What a miss costs | Main risk |
|---|---|---|---|---|
| **A. Provider prompt cache** | Computed attention state for the start of your request | The provider. You only shape the request. | Full input price plus write premium, and higher latency | Silent cost increase |
| **B. Hot session cache** | Current conversation, ready to send | You | A rebuild from layer C | A rebuild that isn't byte-identical breaks layer A |
| **C. Durable session log** | The full history of a session (source of truth) | You | Lost session | Storing *meaning* but not *exact bytes* |
| **D. Tool-result cache** | Results of deterministic tool calls | You | A repeated tool call | Serving a result the caller isn't allowed to see, or stale data |
| **E. Retrieval & embedding cache** | Embeddings, search results | You | A repeated embedding or search call | Stale index |
| **F. Response / semantic cache** | Whole model answers keyed by similar input | You | A model call | Returning a wrong answer for a "similar" question |

The most important interaction in this table: **layer A only hits if layers B and C give back the exact same bytes you sent last time.** Most "mysterious" cache misses in production come from that boundary.

### Why layer A is different from every other cache

With every cache you own, you choose the key, the TTL and the eviction policy. With the provider cache you control none of these. You only control the **bytes you send**. The key is effectively "the exact sequence of bytes up to this point". The TTL is fixed per provider (with a few paid options). Eviction is invisible.

So designing for layer A is not cache engineering in the normal sense. It is **designing your request so that its beginning stays identical** for as long as possible, and only changes at moments you choose.

### Where layer A breaks: ten sources

Every provider-cache miss in a harness comes from one of ten sources. Seven change the request bytes; three cause a miss even when the bytes are identical.

<p align="center"><img src="diagrams/png/what-breaks-the-cache.png" width="900" alt="Where the prompt cache breaks: causes that change each part of the request, and causes outside the request bytes"></p>

| Source | Typical mistake | Covered in |
|---|---|---|
| Layout and serialization | A timestamp in the system prompt; tools in discovery order | [3.2–3.4](#32-lay-the-request-out-in-tiers) |
| Request settings | `tool_choice` or thinking changed for one turn | [3.5](#35-request-settings-that-also-invalidate) |
| Dynamic context | Memory or user preferences rewritten in the system prompt | [3.6](#36-per-turn-context-belongs-in-the-turn) |
| Breakpoint placement | One breakpoint at the end, and a turn that adds 30 blocks | [3.2](#32-lay-the-request-out-in-tiers) |
| Session state | Rebuilding from an event log with slightly different bytes | [4](#4-layers-b-and-c-session-storage-and-exact-rebuilds) |
| Capability changes | Rewriting the tool list when an MCP server connects | [5](#5-capability-changes-tools-mcp-servers-skills-subagents) |
| Lifetime | A 5-minute TTL for an agent that waits 10 minutes on tests | [7](#7-ttl-choice-and-keeping-a-cache-warm), [9](#9-subagents-and-parallel-work) |
| Context management | A sliding window that drops the oldest message every turn | [8](#8-compaction-and-context-editing) |
| Routing | Round-robin across regions or accounts | [11.7](#117-routing-and-cache-affinity), [12](#12-self-hosted-models) |
| Sharing | Tenant-specific text before the shared instructions | [13.1](#131-isolation-at-the-provider-and-what-you-can-share) |

No single fix covers them all, and none of them is "the" cache problem. A harness that handles capability changes perfectly but keeps memory in its system prompt still misses on every memory update. The design work is going through the list and deciding, for each source, what your harness does.

---

## 2. Five ground rules

The rest of the guide is detail. These five rules are the core.

**Rule 1: The request is a pure function of session state.**
Given the same session state, your harness must produce the same bytes, every time, on any machine, after any restart. No clocks, random IDs, dictionary ordering or "whatever order the MCP servers answered in" in the cached part.

**Rule 2: Order content by how often it changes.**
What never changes goes first and what changes every turn goes last. A change only invalidates what comes after it, so the more stable the content, the closer to the start it belongs.

**Rule 3: History is append-only, except at rebase points.**
New things are added at the end. Old content is rewritten (compaction, tool-set rebuild, renderer upgrade) only at moments when the cache is already lost or about to be. Section 6 lists these moments.

**Rule 4: Correctness beats cache.**
If keeping the prefix stable would leave the model with contradictory or stale instructions, rebuild and pay the miss. A removed tool still sitting at the top of the prompt is the classic example.

**Rule 5: Measure cost and quality together.**
Hit rate alone is misleading, because a harness can show a high hit rate and still pay more than with caching off. Cost alone is also misleading, because you can save money by degrading the agent. See [cachebench](../cachebench/README.md).

---

## 3. Layer A: shaping requests for the provider cache

### 3.1 How provider prompt caches work, in one paragraph

The provider processes your request from the first token to the last. On a cache-enabled request, it stores the computed state at certain points (on Anthropic, at the breakpoints you mark; on OpenAI and most others, automatically). On the next request it compares the new bytes with the stored ones from the start. As long as they match, it reuses the stored work. At the first difference it stops reusing and computes the rest from scratch. Cached reads are billed at a steep discount (around 0.1× on Anthropic and OpenAI). Some providers also charge a premium to write a cache entry: on Anthropic, 1.25× for a 5-minute entry and 2× for a 1-hour entry.

Two consequences follow:

- A cached prefix is only worth writing if it gets **read again before it expires**.
- Where the first byte difference falls decides how much you lose.

### 3.2 Lay the request out in tiers

Group content by how often it changes, and put the most stable group first:

<p align="center"><img src="diagrams/png/request-tiers.png" width="900" alt="Lay out the request from least to most frequently changing content, with breakpoints at tier boundaries"></p>

On providers with explicit breakpoints (Anthropic allows 4 per request), a reasonable default is:

| Breakpoint | Placed at the end of | Why |
|---|---|---|
| 1 | Tiers 1–2 (tools and shared instructions) | Shared by every session and tenant using the same tools and prompt |
| 2 | Tier 3a (tenant or workspace text, if any) | Shared by all sessions of one tenant |
| 3 | Tier 3b (session context) | Reused for the whole session |
| 4 | The last message of tier 4 | Moves forward every turn, so the whole conversation stays cached |

A breakpoint below the model's minimum cacheable size caches nothing, so skip it and use the slot elsewhere. When slots run out, the last-message breakpoint matters most, then the end of the system prompt.

On providers with automatic caching (OpenAI's default mode, DeepSeek, Gemini implicit caching, vLLM), you don't place breakpoints, but the ordering still decides how much is reused. OpenAI's newer models also let you mark explicit breakpoints and pass a `prompt_cache_key` that groups related requests.

Two details that catch people on Anthropic:

- **Lookback window.** A breakpoint only finds an earlier cache entry within 20 positions before it. On the Claude API, a run of consecutive `tool_use` blocks counts as one position, and so does a run of `tool_result` blocks; other surfaces may count every block. A breakpoint on the last message works as long as each request adds fewer than 20 positions. A turn that adds more (a document pasted as many parts, many parallel tool results on a surface that counts each one) misses the entire conversation history. The fix is a second breakpoint at the position where the previous request ended, where a cache entry already exists. `stableprefix.LayoutPlanner` adds this "anchor" automatically.
- **The cache becomes readable only after the first response starts.** If you send ten requests in parallel with the same new prefix, all ten pay the write. Send one, wait for its first token, then send the rest (section 9).

### 3.3 Keep volatile values out of the cached part

These must never appear in tiers 1–3:

- current date and time, request IDs, trace IDs
- per-user values inside a prefix shared across users (names, plan tier, quota)
- anything random: sampled few-shot examples, shuffled lists, UUIDs
- feature flags or modes that flip during a session (put them in the tail, or switch modes with a tail instruction instead of swapping the prompt)
- billing or attribution headers rendered into the system prompt

If the model needs the current date, add it as a short line in the **new turn** (tier 5). If it needs to know the user's name, put it in tier 3, the per-session context, not in the shared system prompt.

A real example: one widely used agent template put a timestamp in its system prompt. With caching switched on, its input cost rose to **124% of the uncached cost**, because every call wrote a cache that no later call could read.

### 3.4 Serialize deterministically

Two requests can be identical in meaning and different in bytes. Every one of these has caused real cache misses:

| Source of drift | Fix |
|---|---|
| JSON key order differs between runs or languages | Serialize with sorted keys, or a fixed field order |
| Tool list order depends on discovery order (MCP servers answering in different orders) | Sort tools by a stable key, such as `(source, name)` |
| Whitespace or newline differences (`\r\n` vs `\n`, trailing spaces) | Normalize once when content enters the system |
| Unicode forms (`é` as one or two code points) | Normalize to NFC on input |
| Float formatting (`1.0` vs `1`) in tool schemas or results | Format numbers consistently |
| Regenerated tool-call IDs on rebuild | Store and reuse the original IDs |
| A library upgrade changes how messages are rendered | Version the renderer, and upgrade only at a rebase point (section 6) |
| Thinking or reasoning blocks dropped or reformatted between turns | Keep them exactly as the provider returned them when the provider requires it |

A useful test: render the same stored session twice, in two different processes, and compare the bytes. If they differ, you will see cache misses in production.

### 3.5 Request settings that also invalidate

Some request settings are part of the cached prefix even though they aren't prompt text. Changing them breaks the cache although every prompt byte is the same.

| Provider | Setting changed | What is invalidated |
|---|---|---|
| Anthropic | Tool definitions | Everything |
| Anthropic | Web search or citations toggled, `speed` changed | System prompt and messages |
| Anthropic | `tool_choice`, images added or removed, thinking mode or budget, effort | Messages (thinking and effort also tools and system on some models) |
| OpenAI | `model`, `tools`, `parallel_tool_calls`, `text.format`, `reasoning.effort`, `text.verbosity`, `context_management` | The prefix stops matching |
| Any | The model | Everything; caches are per model |

Harnesses often change these per turn without thinking of them as cache events:

- force a tool for one step (a slash command, a "must search first" rule), then go back to `auto`
- raise thinking or effort for a "hard" question, then lower it again
- switch to a structured-output schema for the final answer

Each switch, and each switch back, re-writes the conversation. Ways to avoid it, in order of preference:

1. **Decide the setting once per session or per agent type,** not per turn.
2. **Express a one-off as text in the new turn,** such as "Use the `search_docs` tool for this step." This is a hint, not a guarantee: measure that the model follows it as reliably as a forced choice.
3. **Run the step with different settings as a separate call** (a side request or a subagent), so the main conversation's cache is untouched.
4. **Use a cache-safe mechanism where the provider has one.** Anthropic documents that on models with per-message effort, an effort change sent as a `role: "system"` message inside `messages` keeps the cached prefix. Setting effort explicitly to the model's default is the same as omitting it.
5. Otherwise accept the miss, and make it deliberate: `stableprefix.ParamGuard` reports every change and can refuse unplanned ones.

### 3.6 Per-turn context belongs in the turn

Some content legitimately changes during a session: the date, the user's saved memory or preferences, retrieved snippets, the current mode, a list of open files. If it lives in the system prompt, every change rewrites the system prompt and the whole conversation after it.

Put it in the **new user message** instead, in a small fixed-format block before the user's text:

```text
<context>
<memory>
preferred_units = imperial
</memory>
</context>
Recall my preferred units.
```

Two rules make this work:

- **Store the message exactly as sent.** The next request must contain the same bytes in history. If you add context to the request but store only the user's text, history no longer matches and the cache misses.
- **Only send what changed.** Content that is fixed for the whole session (the user's memory at session start) can go in the session part of the system prompt. Changes during the session go in the turn where they happen.

This is also better for quality. The model sees the newest value last, next to the question, instead of an old value in the system prompt contradicted by a later message. In cachebench's `memory.update` scenario, both approaches answer correctly, and the turn-based one costs about half as much.

---

## 4. Layers B and C: session storage and exact rebuilds

This is the most common source of cache misses that teams don't know about.

### 4.1 The problem

A typical harness keeps the live conversation in a fast store (Redis or memory) and a durable record somewhere else (Firestore, Postgres, an event log). When the fast copy is missing because of a TTL expiry, a restart, a request landing on a different pod, or a resumed session, the harness **rebuilds** the conversation from the durable record.

The provider doesn't know a rebuild happened. It only compares bytes. If the rebuilt request differs from what was sent before by even one byte, the cache misses, and you pay a full cache write even though the provider still had a valid entry.

Rebuilds drift because durable stores usually save **events or meaning**, not the **exact rendered request**:

- the document store returns fields in a different order
- timestamps or numbers are re-formatted
- tool results were stored after post-processing, not as sent
- provider-specific blocks (thinking, citations, cache markers) weren't stored
- messages are grouped or merged differently by the rebuild code

### 4.2 The fix: store rendered blocks, chain their hashes

Store two things for every message added to a session:

1. **The rendered block**, the exact bytes that were sent to the provider for that message, canonicalized as in section 3.4.
2. **A chained prefix hash**: `hash[n] = H(hash[n-1] + block[n])`.

You can keep your existing event log for auditing and analytics. The rendered blocks are an additional record whose only job is to make rebuilds exact.

Then a rebuild is just concatenation of the stored blocks, and you can **verify** it before sending: recompute the hash chain and compare it with the stored hashes. A mismatch means a bug in storage or ordering, and you catch it before it costs money, not three weeks later in a billing report.

<p align="center"><img src="diagrams/png/exact-rebuild-sequence.png" width="900" alt="Loading a session: hot cache hit, or rebuild from the durable log with hash-chain verification"></p>

### 4.3 Write path rules

- **Durable first, then hot.** Append to layer C before updating layer B, so a crash never leaves the hot cache ahead of the source of truth.
- **Make appends idempotent.** Key each block by `(session_id, sequence_number)`. A retried write must not create a duplicate, because a duplicate block changes the bytes.
- **Store provider responses exactly.** The assistant message you append should be the provider's response content, not a cleaned-up version, unless you deliberately rewrite it at a rebase point.

### 4.4 Align the hot cache TTL with the provider TTL

If your hot cache (B) expires **before** the provider cache (A), every hot-cache miss triggers a rebuild while the provider is still warm. That's fine if rebuilds are exact, but it adds latency and gives drift a chance to cost money.

A simple rule: **hot cache TTL ≥ the longest provider cache TTL you use**, plus a margin. If you use Anthropic's 1-hour cache, don't expire Redis after 10 minutes.

### 4.5 Renderer and schema versions

Sooner or later you'll change how messages are rendered: a new SDK, a new system prompt layout, a new provider format. Treat this as a planned rebase:

- store a `renderer_version` with each session
- keep old sessions on the old renderer until their next rebase point
- switch them to the new renderer at that point, when the cache is already cold or being rewritten

This avoids a fleet-wide cache cold start at every deploy.

---

## 5. Capability changes: tools, MCP servers, skills, subagents

### 5.1 Why this matters

Tool definitions sit at the very start of the request on most providers. In a modern harness the set of capabilities changes during a session:

- a user connects or disconnects an MCP server
- a skill gets loaded on demand
- a new subagent type is registered, or the list of available agents changes
- a permission change removes a tool ("read-only mode")

Each of these, done naively, changes the start of the request and throws away the whole cached conversation.

Many changes are hidden inside **descriptions**. A dispatcher tool like "spawn subagent" often lists the available agents in its description, and a skill tool lists available skills. Adding a subagent then changes a tool *description*, not the tool list. In one production harness, the dynamically rendered agent list alone caused about 10% of all cache-write tokens.

### 5.2 The options

| Option | How it works | Cache | Quality risk |
|---|---|---|---|
| **Rebuild the top** | Send the new full tool set | Full miss | None. The model sees one consistent tool list. |
| **Native positional change** | Provider feature for adding or removing a tool at a point in the conversation (Anthropic `tool_addition` / `tool_removal`, OpenAI `additional_tools` / `tool_search`) | Kept | Low. The provider handles the change. |
| **Masking** | Keep all tools declared, restrict which may be called per request (OpenAI `allowed_tools`) | Kept | Low |
| **Note at the end** | Tool list unchanged; a short message at the end says what was added or removed | Kept | **Additions: low. Removals: real.** The top still says the tool exists and the end says it doesn't. |
| **Router tool** | A fixed "find and call a tool" meta-tool; new tools are reached through it | Kept | Medium. Indirect calls are less reliable. Measure before using. |

Support for native positional changes varies by provider, surface and model. As of November 2026, for example, Anthropic supports adding tools *by value* only on some surfaces; others accept only tools already declared up front, and some reject the feature entirely. Older models may reject it too. **Check the [support matrix](../support-matrix/), don't assume.**

### 5.3 Decision policy

<p align="center"><img src="diagrams/png/capability-change-policy.png" width="900" alt="Decision policy for a capability change: native, note, or rebuild"></p>

The reasoning behind each branch:

- **Removals rebuild when native removal isn't available.** A removed tool left at the top is an instruction the model may follow. If the removal is for permission or safety reasons, a wrong call is not just a wasted turn.
- **Additions can be announced at the end.** A new tool announced at the end doesn't contradict anything above it.
- **Changes hidden in tool descriptions** (such as a list of available subagents) are best removed by design rather than handled here. See 5.4.
- **Pending changes have a limit.** Many notes stacked at the end make it harder for the model to know what's actually available. After a threshold, rebuild. The right threshold depends on the model, so set it from [cachebench](../cachebench/README.md) runs, not by guessing.

### 5.4 Design rules that make capability changes cheaper

1. **Keep the always-present core small and stable.** Declare a core tool set that rarely changes. Dynamic capabilities should be the exception.
2. **Take lists out of descriptions.** Instead of "Spawn a subagent. Available agents: A, B, C…", write "Spawn a subagent. Use `list_agents` to see which are available." The description never changes; the list is fetched when needed and lands in history, at the end.
3. **Declare known tools up front where the provider allows deferring them.** Tools that *might* become available can be declared from the start but marked as deferred (Anthropic `defer_loading`), then enabled by reference later. Only truly unknown tools, like a newly connected MCP server, need to be added by value.
4. **Always enforce availability in the executor.** The prompt is not a security boundary. Whatever the model sees, the executor must reject calls to tools the caller isn't currently allowed to use, and return a clear error the model can recover from.
5. **Sort tools deterministically** (section 3.4), so the same set always renders identically.

---

## 6. Rebase points: when it's free to rebuild

A **rebase point** is a moment when the provider cache is already lost, or you're about to rewrite the prefix anyway. Rewriting the prefix costs nothing extra at that moment, so do all the deferred cleanup then:

| Rebase point | Why the cache is already lost or being rewritten |
|---|---|
| Session start or resume after a long gap | No warm cache exists |
| Idle time longer than the provider TTL | The cache expired |
| Compaction | You are rewriting history anyway |
| Model switch (fallback or user choice) | Caches are per model |
| Provider switch | Caches are per provider |
| Planned renderer or prompt version upgrade | Must happen at some point; this is the cheapest one |

At a rebase point, the harness should:

1. Fold pending capability changes into the top: rebuild the tool list, drop the "tool added/removed" notes.
2. Apply a pending renderer upgrade.
3. Run compaction if it was due.
4. Re-render from canonical state and store the new rendered blocks and hash chain.

Rebase points turn "should I break the cache now?" into "I'll do it when it's free", which removes most of the cost of keeping the prompt clean.

To use rebase points you need to **know** when the cache is cold. Track the time of the last request per session and compare it with the provider TTL from the support matrix. Better still, read the provider's usage fields: a response with zero cache-read tokens on a large prompt tells you the cache was cold.

---

## 7. TTL choice and keeping a cache warm

### 7.1 Picking a TTL

Some providers offer more than one cache lifetime at different write prices. On Anthropic, a 5-minute entry costs 1.25× to write and a 1-hour entry costs 2×; reads are 0.1× either way. OpenAI's newer models default to 30 minutes and offer a 12-hour option.

**Break-even.** With write multiplier `w` and read multiplier `r`, a cached prefix pays off after `n` reads when:

```text
w + r·n  <  1 + n        →        n  >  (w − 1) / (1 − r)
```

- 5-minute Anthropic entry (`w = 1.25`, `r = 0.1`): pays off after **1** read.
- 1-hour Anthropic entry (`w = 2.0`, `r = 0.1`): pays off after **2** reads.

So the question for each prefix is: **how many times will this be read before the TTL runs out?**

- Interactive agent with frequent turns: the short TTL, refreshed by each read, is usually enough.
- Agents that wait on humans (approvals, reviews) or long tools: gaps often exceed 5 minutes. The 1-hour tier is usually cheaper than re-writing every time.
- Prefixes shared across many sessions (tiers 1–2): reads come from many sessions, so even the short TTL stays warm under steady traffic.

**Choose the TTL from observed pauses, not a guess.** `stableprefix.TTLAdvisor` keeps the recent gaps between a session's requests and picks the TTL with the lowest expected cost per request, counting the first write at that TTL's price. Two details matter:

- Count only real pauses (longer than ~30 seconds). The short gaps inside an agent's tool loop say nothing about which TTL fits.
- **Switch TTL only when the cache is cold anyway.** Moving a warm prefix to a longer TTL writes it again at the higher price. In cachebench's `ttl.idle` scenario, switching mid-session made the result worse than not switching at all; switching at the next cold moment fixed it.

### 7.2 Keeping a cache warm

A **keepalive** re-sends the cached prefix with a tiny request, so the entry's lifetime is refreshed while the agent waits. It works, but it is easy to get wrong:

- **Ping just inside the TTL, not often.** For a 5-minute TTL, about every 4 minutes is enough. Pinging every 30 seconds costs roughly 8× more for the same protection.
- **Never ping past the real expiry.** A ping that arrives after the entry expired writes a fresh entry at the premium price. Several of those cost more than letting it expire once.
- **Only keep warm when a resume is likely and the wait is bounded.** Past a certain idle length (roughly 45 minutes for a 100K-token prefix on Anthropic's 5-minute tier), the pings cost more than one re-write. Past that, let it expire or use a longer TTL tier.
- **Never keep a finished session warm.**
- **Expect the economics to change.** If many clients keep caches warm artificially, providers have reason to start charging for how long an entry is held. Gemini's explicit cache already bills storage per token-hour. Don't build a design that only works if keepalive stays cheap.

### 7.3 Measure real expiry

Documented TTLs and observed behaviour differ. Some providers expire sharply at the TTL; others decay gradually or keep entries longer than documented. The [support matrix probes](../support-matrix/) measure this. Base keepalive and rebase-point timing on measured values.

---

## 8. Compaction and context editing

Compaction (summarizing old history) and context editing (clearing old tool results) both **rewrite the middle of the conversation**. Those are exactly the bytes the cache depends on, so both have a direct cache cost on top of their own cost.

### 8.1 Trim in batches, not every turn

The most expensive pattern is the most common one: a **sliding window** that drops the oldest message whenever the context is over budget. Once the budget is reached, it drops something on every turn, so the start of history changes on every request and the conversation is never read from cache. Clearing one old tool result per turn has the same effect.

Trim with two thresholds instead:

- When the context passes a **high watermark**, trim down to a **low watermark** in one go.
- Between the two, history only grows, so every request reads the cache.
- When the cache is cold anyway (a pause past the TTL, a model switch, a restored session), trim early if the context is above the midpoint. It costs almost nothing then.

Clear the **oldest** tool results first, replace them with a fixed placeholder so the message structure and tool-call pairing stay intact, and never touch the last few messages. If clearing is not enough, summarize instead. `stableprefix.ContextManager` implements this. In cachebench's `context.window` scenario, the sliding window costs about twice as much as batched trimming for the same answers.

The gap between the watermarks is a trade-off: a wider gap means fewer rewrites but more tokens re-read on each request. `stableprefix.context.break_even_requests()` tells you how many requests a given trim needs to pay for itself.

### 8.2 Decide with a cost comparison, not a token threshold

Most harnesses compact when the context reaches X tokens. A better trigger compares costs. Compaction pays off only if:

```text
saved future read cost  >  cache re-write cost  +  cost of producing the summary
                           +  cost of re-fetching anything the summary dropped
```

Long-running sessions that will continue for many more turns usually pass this test. Sessions that are about to end usually don't.

### 8.3 Compact at rebase points

If the session is idle past the TTL, the cache is gone anyway, so compact then. Compacting a warm session throws away a cache you already paid for.

### 8.4 Trim tool output before it enters the context

The cheapest compaction happens before anything is cached. Strip noise from tool results **before** appending them: repeated headers, whitespace, boilerplate, duplicate lines, very long logs. Nothing already cached changes, so there is zero cache cost, and every later turn is smaller.

### 8.5 Where the rewrite starts decides its cost

A rewrite invalidates everything after the first changed message. Removing content near the start invalidates almost everything; removing recent tool results near the end only invalidates the end. Batched trimming of old content (8.1) pays the large rewrite rarely; removing recent content is cheap but helps less, because recent results are usually the ones the model still needs.

### 8.6 Provider-side context editing has the same cost

Server-side features that clear old tool results also invalidate the cached prefix from the point of the edit. Use them, but on the same cost-comparison basis as compaction.

---

## 9. Subagents and parallel work

Each subagent is a new conversation with its own prefix. Without care, every spawn pays a full cache write for content that is mostly identical across spawns. In one measured case, about 80% of a 37K-token subagent context was re-written on every spawn.

**Share the static prefix across subagents of the same type.** Give all subagents of one type the same tools and the same system prompt, byte for byte, and put the task-specific instructions in the first *user* message, not the system prompt. Then all spawns of that type share one cached prefix.

**Warm first, then fan out.** A cache entry becomes readable only after the first response starts. To spawn ten subagents in parallel:

<p align="center"><img src="diagrams/png/subagent-fanout.png" width="900" alt="Warm the shared prefix with one subagent before fanning out the rest"></p>

Sending all ten at once makes all ten pay the write.

**Don't spawn for small tasks.** A subagent has a fixed startup cost (its prefix). If the actual work is a few thousand tokens, doing it in the main agent is usually cheaper and faster.

**Keep main-agent and subagent metrics separate.** Subagent cold starts disappear into the average if you only look at totals.

---

## 10. Layers D to F: local caches you own

These caches are entirely under your control, so the usual cache design applies: key, TTL, invalidation, and isolation. They also have a useful side effect on layer A. **A tool-result cache makes repeated runs return identical bytes**, which helps retries and replays hit the provider cache.

### 10.1 Tool-result cache (layer D)

Cache a tool result only if the tool is:

- **read-only** (no side effects), and
- **deterministic for a given input and data version.**

Never cache tools that write, send, pay, delete, or depend on the current time.

The cache key must include everything that can change the answer:

```text
key = hash(
  tool_name,
  tool_version,            # schema or implementation version
  canonical(arguments),    # sorted, normalized
  tenant_id,
  principal_or_role,       # who is asking — results differ under access control
  data_version             # e.g. table snapshot, index version, ETag
)
```

**The caller's identity is part of the key.** Under row-level security or role-based access, two users running the same query can get different results. A tool-result cache keyed without the principal leaks data across users.

TTL should follow the freshness of the underlying data, not the provider TTL. Prefer explicit invalidation (data version changes) over short TTLs.

### 10.2 Retrieval and embedding cache (layer E)

- **Embeddings:** key by `(model, model_version, normalized_text)`. Embeddings are deterministic for a fixed model, so they're safe and valuable to cache.
- **Search results:** key by `(index_version, normalized_query, filters, principal)`. Invalidate when the index is rebuilt.
- **Keep retrieved context stable within a session.** If a retrieval step returns the same documents in a different order on the next turn, and those documents are in the prompt, the bytes change. Sort results deterministically where order doesn't matter.

### 10.3 Response / semantic cache (layer F)

A semantic cache returns a stored model answer when a new input is "similar enough" to an old one. It's useful for narrow cases, like the first turn of a support bot answering common questions. For agents it usually performs badly:

- An agent step's input includes the whole history and tool results, so it is rarely similar to any previous step. Measured hit rates on agent workloads are in the low single digits.
- A wrong hit is a **correctness** failure, not a slow path: "cancel my subscription" matched to "cancel my appointment".
- The similarity lookup adds latency to every step, hit or miss.

If you use one, restrict it to stateless entry points, add strict similarity thresholds, include tenant and permission scope in the key, and measure false-hit rate, not just hit rate.

---

## 11. Multi-provider setups, fallbacks and failure modes

### 11.1 Let a capability table drive behaviour

Providers differ in ways that change what your harness should do:

| Difference | Example of why it matters |
|---|---|
| Explicit breakpoints vs automatic caching | Whether you place markers at all |
| Minimum cacheable size per model | Below it, nothing is cached and **no error is returned** |
| TTL options and prices | Keepalive interval, TTL tier choice |
| Native tool add/remove support, and in which form | Which branch of the policy in section 5.3 applies |
| Whether a request field is accepted | Some surfaces reject fields other surfaces accept (a 400 error, not a silent ignore) |
| Cache isolation scope (organization, workspace, account) | Multi-tenant design (section 13) |
| Whether cached reads count toward rate limits | Capacity planning |
| Usage field names | Metrics and cost accounting |

Don't scatter these as `if provider == ...` checks across the codebase. Keep them in one capability table (this repository's [support matrix](../support-matrix/) is a starting point), and make each feature check the table.

### 11.2 Fallback chain for each feature

For every cache-related feature, define what to do when the preferred mechanism isn't available:

<p align="center"><img src="diagrams/png/fallback-chain.png" width="900" alt="Every cache feature falls back from native to emulation to a full rebuild"></p>

The last step of every chain is **rebuild**, which is always correct, just more expensive. Correctness never depends on a cache feature being available.

### 11.3 Model and provider failover

When you fail over to another model or provider, the cache is cold by definition. Plan for it:

- **Budget for it.** A failover during a long session re-sends the whole context at full price. If failovers are frequent, that cost belongs in your capacity planning.
- **Render per provider from a neutral canonical form.** Store sessions in your own provider-neutral format, render to each provider's format on demand, and store the rendered blocks per provider. Then failing back to the original provider can still hit its cache if it hasn't expired.
- **Treat failover as a rebase point.** Since the cache is cold anyway, apply pending cleanup at that moment.

### 11.4 Gateways and proxies

A gateway between your harness and the provider can break caching in two quiet ways:

- **Stripped markers or fields.** Several gateways and SDKs have shipped bugs that drop cache markers or diagnostic fields before the request reaches the provider. The result is zero cache tokens on every request, with no error. Add a test that sends two identical large requests and asserts the second one reports cached tokens.
- **Shared credentials across customers.** A gateway that sends all users' traffic under one provider account can make users share a cache, which opens a timing side channel (section 13). Prefer bring-your-own-key modes or per-tenant credentials for sensitive workloads.

### 11.5 Treat a cache failure as a cost incident

A provider-side cache problem, a gateway regression or a bad deploy that adds a timestamp to the prompt all look the same in production: costs jump and nothing errors. Put guards in place:

- alert when the cache read ratio drops sharply against its recent baseline
- alert on cost per session or per task, not only total spend
- consider a cost circuit breaker for runaway sessions
- keep enough per-request data to answer "what changed?" (section 14)

### 11.6 Retries

A retry should send **exactly the same bytes** as the original request. Re-rendering for a retry risks drift. Keep the rendered request until it succeeds, and retry with that.

### 11.7 Routing and cache affinity

A prompt cache is local to where it was written. Anthropic caches are separate per organization (and per workspace on the Claude API); treat different regions, accounts and deployments as separate caches. OpenAI keeps entries on individual machines and routes by a hash of the prefix plus an optional `prompt_cache_key`.

So the way you spread traffic decides your hit rate:

- **Route by session, not per request.** Round-robin or least-loaded routing across regions or accounts sends consecutive turns of one conversation to different caches. With short gaps each cache may still be warm when the session comes back to it; with longer gaps (a user reading, a slow tool) most requests become cold starts. In cachebench's `routing.regions` scenario, round-robin over three regions cost more than caching off.
- **Use rendezvous (highest-random-weight) hashing** to map a session to an endpoint. A session always lands on the same endpoint, and when one endpoint goes down only its sessions move. When it comes back they move back, and their old cache may still be warm. `stableprefix.pick_endpoint` does this in a few lines.
- **Give related requests a stable cache key** on providers that take one (`prompt_cache_key`), and spread a very busy shared prefix over a few keys deterministically (`stableprefix.sharded_key`) rather than one key per request.
- **Weigh failover against waiting.** Moving a session costs about `(write − read) × prefix tokens` on the next request (`stableprefix.failover_cost`). For a short outage on a long session, a brief retry on the home endpoint can be cheaper than moving.

---

## 12. Self-hosted models

When you run models yourself (vLLM, SGLang, TensorRT-LLM), prefix caching is usually automatic and free, but it lives in GPU memory on a specific replica. The problems move from pricing to **placement and eviction**.

- **Route a session to the replica that has its prefix.** Use prefix-aware or session-affinity routing (for example SGLang's router, vLLM's production-stack router, or llm-d). Round-robin load balancing spreads one session across replicas and gets almost no reuse.
- **Balance affinity against load.** Pure affinity sends everything that shares a hot prefix to one busy replica. Good routers score both cache overlap and current load.
- **Agents pause, and LRU eviction punishes pauses.** During a long tool call, a session's cache entries look unused and get evicted, so the next turn recomputes everything. Larger host-memory or disk KV offload tiers (for example LMCache) help, and so does giving active sessions priority over finished ones.
- **Watch for a feedback loop under load.** High load causes eviction, eviction causes recomputation, and recomputation causes more load. Monitor prefix-cache hit rate per replica alongside latency.

All the request-shaping rules from sections 3–9 still apply. The engine still needs identical bytes to reuse a prefix.

---

## 13. Security and multi-tenancy

### 13.1 Isolation at the provider, and what you can share

Providers isolate caches by account, organization or workspace, and the scope differs by provider and surface. If your harness serves many customers through one provider account, their requests may share a cache. That's fine for a shared system prompt, but sensitive per-customer content should not sit in a prefix that another tenant could match.

Within one isolation scope, sharing is worth designing for. A long system prompt that is the same for every customer can be written once and read by every session, but only if it comes **first**. A common mistake is to start the system prompt with the customer's name ("You are the support assistant for Acme…") and append the shared instructions after it. Then no two tenants share anything, and every new session writes the whole prompt again.

Order system text by how widely it is shared: global instructions, then tenant text, then session text, with a breakpoint at the end of each group (`stableprefix.Segment` scopes do this). In cachebench's `sharing.tenants` scenario this halves the cost of starting sessions for new tenants.

### 13.2 Timing side channels

A cache hit returns faster than a miss. Anyone who shares your cache can, in principle, test whether a given prefix is cached, and so learn something about what others sent. Research has demonstrated this across providers and through shared-credential gateways. Practical rules:

- don't put secrets or other tenants' data in prefixes shared across tenants
- prefer per-tenant credentials or bring-your-own-key through gateways
- treat a proprietary system prompt as something that could be observed

### 13.3 Local caches follow your data rules

Layers B–F are your data stores and inherit your obligations:

- **Access control:** tool-result and retrieval caches must be keyed by tenant and principal (section 10.1).
- **Retention and deletion:** a deletion request must purge the session log, the hot cache, and any tool-result or retrieval cache entries derived from that user's data.
- **Residency:** if sessions must stay in a region, so must every cache layer that holds them.

On the provider side, check how each provider treats cached data under its retention terms (for example, whether caching is covered by zero-data-retention agreements on that surface). This differs by provider and surface.

---

## 14. Observability

You cannot fix what you cannot see, and cache failures don't produce errors. Log enough on every request to answer three questions: **Did it hit? If not, what changed? What did it cost?**

### 14.1 Per-request fields

| Field | Why |
|---|---|
| provider, surface, model | Caches are per model and surface |
| session ID, sequence number, agent type (main or subagent type) | Separate subagent cold starts from main-agent behaviour |
| normalized usage: cache read, cache write (per TTL), uncached input, output | Cost decomposition. Field names differ per provider, so normalize them. |
| a hash of each section: each tool, system prompt, session context, history | Find exactly which part changed when a cache misses |
| time since the previous request in this session | Separate expiry misses from content misses |
| the event before this request (tool added, rebuild, compaction, failover…) | Attribute misses to causes |
| rebase flag | Know which misses were planned |
| provider-reported miss reason, where available | Anthropic and OpenAI now report why a cache missed on some surfaces |

If you use OpenTelemetry, the GenAI semantic conventions define cache token attributes (`gen_ai.usage.cache_read.input_tokens` and related). One trap: in those conventions, input tokens *include* cached tokens, so subtract cached tokens before pricing the rest at full rate.

### 14.2 Metrics to track

Full definitions are in [cachebench METHOD.md](../cachebench/METHOD.md). The essentials:

- **Cost multiplier.** Actual input cost divided by the cost with caching off. Below 1, caching helps; above 1, it's costing you.
- **Reads per write.** Are you writing caches that get read?
- **Cache kept after each event type.** How much of the cache survives a tool change, a rebuild, a compaction.
- **Unplanned misses per 100 turns, by cause.**
- **Rebuild drift rate.** How often a rebuilt session fails hash verification.

### 14.3 Regression tests

Cache layout breaks quietly when someone edits a prompt or upgrades a library. Add a CI check that replays a recorded session and fails if:

- a section that should be stable changed bytes, or
- the cost multiplier rose beyond a threshold.

[cachebench](../cachebench/README.md) is designed to serve as this check.

---

## 15. Design checklist

**Request layout**
- [ ] Content ordered from least to most frequently changing
- [ ] No timestamps, IDs, random values or per-user values in shared tiers
- [ ] Tools sorted deterministically; JSON serialized deterministically
- [ ] Breakpoints placed at tier boundaries and on the last message (explicit-breakpoint providers)
- [ ] Prefix above the provider's minimum cacheable size for the model in use

**Session storage**
- [ ] Rendered blocks stored exactly as sent, with a chained prefix hash
- [ ] Rebuilds verified against stored hashes before sending
- [ ] Durable write before hot-cache write; idempotent appends
- [ ] Hot-cache TTL ≥ provider-cache TTL
- [ ] Renderer version stored per session; upgrades applied at rebase points

**Capability changes**
- [ ] Native positional tool changes used where supported (per support matrix)
- [ ] Removals rebuild the prefix when native removal isn't available
- [ ] Threshold on pending changes before a rebuild, set from measurement
- [ ] No dynamic lists inside tool descriptions
- [ ] Availability enforced in the executor, not only in the prompt

**Request settings and per-turn context**
- [ ] `tool_choice`, thinking, effort and output format fixed per session or agent type
- [ ] One-off settings expressed as text, a side call, or a cache-safe provider mechanism
- [ ] Date, memory, retrieved snippets and modes sent in the new turn, and stored exactly as sent

**Sharing and routing**
- [ ] System text ordered global → tenant → session, with a breakpoint after each
- [ ] Sessions routed to a fixed region or endpoint (rendezvous hashing), not per request
- [ ] Failover cost known; fail back to the home endpoint when it recovers

**Breakpoints**
- [ ] A second breakpoint where the last request ended when a turn adds many blocks
- [ ] No breakpoint on a prefix below the minimum cacheable size

**Timing**
- [ ] TTL tier chosen from observed pauses, and changed only when the cache is cold
- [ ] Keepalive (if used) just inside the TTL, only within its break-even window
- [ ] Compaction and other rewrites deferred to rebase points where possible
- [ ] History trimmed in batches between two watermarks, never one message per turn

**Subagents**
- [ ] Shared, byte-identical prefix per subagent type
- [ ] First spawn warms the cache before a parallel fan-out
- [ ] Small tasks stay in the main agent

**Local caches**
- [ ] Only read-only, deterministic tools cached
- [ ] Tenant, principal and data version in every tool-result and retrieval cache key
- [ ] Deletion requests purge all cache layers

**Multi-provider and safety**
- [ ] Provider differences read from one capability table
- [ ] Every cache feature has a fallback chain ending in "rebuild"
- [ ] Failover cost budgeted; per-provider rendered blocks stored
- [ ] Gateway tested end to end for cache tokens > 0
- [ ] No secrets in prefixes shared across tenants

**Observability**
- [ ] Normalized cache usage and per-section hashes logged per request
- [ ] Main-agent and subagent metrics separated
- [ ] Alerts on cache read ratio drops and cost per task
- [ ] CI regression check on a recorded session

---

## 16. Further reading

Provider documentation:

- Anthropic: [Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching), [Mid-conversation system messages and tool changes](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages), [Tool search](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool)
- OpenAI: [Prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching), [Prompt Caching 201](https://developers.openai.com/cookbook/examples/prompt_caching_201), [Tool search](https://developers.openai.com/api/docs/guides/tools-tool-search)
- AWS: [Bedrock prompt caching](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html), [Claude tool use on Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-anthropic-claude-messages-tool-use.html)
- Google Cloud: [Context caching overview](https://cloud.google.com/vertex-ai/generative-ai/docs/context-cache/context-cache-overview)
- OpenTelemetry: [GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/registry/attributes/gen-ai/)

Research:

- Lumer et al., [Don't Break the Cache: An Evaluation of Prompt Caching for Long-Horizon Agentic Tasks](https://arxiv.org/abs/2601.06007)
- [Keeping the Cache Warm Pays: Keepalive Economics for Agentic Workloads](https://arxiv.org/abs/2607.19214)
- [System Optimizations for Cost-Efficient Agent Harnesses](https://arxiv.org/abs/2611.12122)
- [From LLM Inference to Agentic Workloads: Characterization and Implications for Serving Systems](https://arxiv.org/abs/2608.15127)
- [CacheWise: KV cache management for serving LLM coding agents](https://arxiv.org/abs/2606.16824)
- [CacheRouter: tool routing with cache-preserving main-model isolation](https://arxiv.org/abs/2608.22708)
- [Cache-Aware Prompt Compression: A Two-Tier Cost Model for LLM API Caching](https://arxiv.org/abs/2607.15516)
- [CacheProbe: Auditing Prompt Cache Isolation in Gateway APIs](https://arxiv.org/abs/2605.30613)
- Gu et al., [Auditing Prompt Caching in Language Model APIs](https://arxiv.org/abs/2502.07776)
