# stableprefix

**A small, low-dependency library that keeps an agent harness's prompt cache warm, without hurting the agent's behaviour.**

> **Status: v0.2, alpha.** Implemented and tested (Python 3.10+, no required dependencies). The API may still change before 1.0. The design follows the [design guide](../docs/design-guide.md), and the library is evaluated with [cachebench](../cachebench/): see the [example results](../examples/README.md).

```bash
pip install -e ./stableprefix              # from the repository root
pip install -e "./stableprefix[redis]"     # optional backends: redis, firestore, postgres; and otel
```

---

## What it guarantees

> **Same session state in → same request bytes out. Content is ordered by how often it changes. New content is added at the end. The start of the request changes only when it must (for correctness) or when it is free (the cache is cold anyway). And when a miss happens, you can see why and what it cost.**

The prompt cache breaks for [ten different reasons](../README.md#what-breaks-the-cache). The library has one small part for each group of them. Every part is independent: adopt the one that matches your biggest cost first, and add others later.

## The parts

| Part | Source of misses it handles | Adopt it if… |
|---|---|---|
| [**Layout planner**](#1-layout-planner) | Layout, sharing across tenants, breakpoint placement, per-turn context | You build requests by hand and want ordering and breakpoints done right |
| [**Settings guard**](#2-settings-guard) | `tool_choice`, thinking, effort and other settings that silently invalidate | Your harness changes request settings during a session |
| [**Context manager**](#3-context-manager) | Trimming and clearing that rewrite old history | Long sessions outgrow the context window or get expensive |
| [**Capability ledger**](#4-capability-ledger) | Tools, MCP servers, skills and subagents added or removed | Users or the agent can change capabilities mid-session |
| [**Session store**](#5-session-store) | Rebuilds from storage with different bytes | You keep sessions in Redis, Firestore, Postgres or similar and ever rebuild them |
| [**Warmth**](#6-warmth-ttl-keep-alive-fan-out) | Expiry during pauses; parallel requests before the first write | Sessions pause (users, long tools, approvals) or fan out subagents |
| [**Routing**](#7-routing) | One session spread across regions, accounts or machines | You run more than one region, account or deployment |
| [**Layout check**](#8-layout-check) | Catches all of the above before a request is sent | Always. It is the cheapest part to adopt. |
| [**Cache tracker**](#9-cache-tracker) | Shows each miss, its cause and its cost | Always, especially on surfaces without native cache diagnostics |

<p align="center"><img src="../docs/diagrams/png/stableprefix-parts.png" width="900" alt="The parts of stableprefix and where each one acts during a harness turn"></p>

The library never sends requests and never sits in your request path. Your provider client, your request format and your agent loop stay yours.

---

## 1. Layout planner

### The problem

Where content sits in the request decides how much of it can be reused. A date in the system prompt, a tenant name before shared instructions, a memory update rewritten into the system prompt, or a single breakpoint that is too far from the last cache entry each cost a full re-write, and none of them raises an error.

### How it works

`LayoutPlanner.build()` assembles an Anthropic Messages request from parts you give it:

- **Tools** sorted by name (optional), so the same set always renders the same.
- **System segments** with a scope: `global` (same for everyone), `tenant` (same for one customer), `session` (same for one conversation). They are emitted in that order, so two tenants still share the global part of the cache.
- **Breakpoints** at the end of each scope group and on the last message. A breakpoint on a prefix below the model's minimum size is skipped. When slots run out, the last message wins, then the end of the system prompt.
- **An anchor breakpoint** at the block where the previous request ended, when a turn added many blocks. Anthropic looks back only 20 positions from a breakpoint for an earlier cache entry; without the anchor, a turn that pastes a long document as many parts misses the whole history.
- **TTLs**: `stable_ttl` for tools and system, `history_ttl` for messages. The 1-hour entries must come before 5-minute ones; the planner refuses the reverse.

Per-turn context (date, memory changes, retrieved snippets, mode) goes into the new user message with `turn_message()`, in a fixed format. **Store that message exactly as sent**: the planner builds requests, it doesn't store anything.

```python
from stableprefix import LayoutConfig, LayoutPlanner, Segment, turn_message

planner = LayoutPlanner(LayoutConfig.for_target(target, stable_ttl=None))   # one planner per session

msg = turn_message("What changed in the report?", [("date", "2026-11-29"), ("memory", "units = metric")])
store.append(session_id, [msg])                                 # what you send is what you store

layout = planner.build(
    model="claude-opus-5-5",
    tools=tools,
    segments=[Segment("instructions", SHARED_PROMPT, "global"),
              Segment("tenant", tenant_policies, "tenant"),
              Segment("session", project_notes, "session")],
    messages=store.load(session_id),
    params={"max_tokens": 4096},
)
request = layout.request          # layout.breakpoints says where each breakpoint went and why
```

After you rewrite history (compaction, trimming), call `planner.reset()`: the previous end position no longer exists.

## 2. Settings guard

### The problem

Some request settings are part of the cached prefix. On Anthropic, changing `tool_choice`, the thinking configuration or effort invalidates the cached conversation; toggling web search or `speed` also invalidates the system prompt. On OpenAI, changing `model`, `tools`, `reasoning.effort`, `text.format` and a few others stops the prefix from matching. Harness code often flips these per turn: force a tool for one step, raise thinking for a hard question. Each switch and each switch back re-writes the conversation.

### How it works

`param_changes(previous, current, target)` lists the settings that differ and the first cache level each one invalidates, from the support matrix. `ParamGuard` pins a session's settings and reports changes (`mode="warn"`) or refuses unplanned ones (`mode="raise"`, override with `allow=True`).

```python
from stableprefix import ParamGuard
from stableprefix.params import steer_text

guard = ParamGuard(target, mode="raise")
guard.check(request)                                  # first request pins the settings
...
user_text = steer_text("search_docs") + "\n" + user_text  # a hint instead of forcing tool_choice
```

What to do instead of a per-turn change is in the [design guide, 3.5](../docs/design-guide.md#35-request-settings-that-also-invalidate). A text hint is not a guarantee; measure that your model follows it.

## 3. Context manager

### The problem

Any edit to old history is a rewrite: everything after the first changed message is written again. A sliding window, or clearing one old tool result per turn, does that on every request once the context is full, so the conversation is never read from cache.

### How it works

Trim in batches between two watermarks. When the context passes `high_watermark`, clear the oldest tool results down to `low_watermark` in one go; between the two, history only grows. When the cache is cold anyway, trim early if the context is above the midpoint, because it costs almost nothing then.

```python
from stableprefix import ContextManager, ContextPolicy
from stableprefix.context import message_tokens

ctx = ContextManager(ContextPolicy(high_watermark=120_000, low_watermark=60_000, keep_recent=6))

history = store.load(session_id)
decision = ctx.decide(message_tokens(history), cache_cold=tracker_says_cold)
if decision.action == "trim":
    trimmed, removed, enough = ctx.apply(history, decision)
    if not enough:
        trimmed = summarize(history)          # clearing wasn't enough: compact instead
    store.rewrite(session_id, trimmed)
    planner.reset()                           # and mark the next request as a planned rebuild
```

Cleared results are replaced by a fixed placeholder, oldest first, keeping the message structure and tool-call pairing intact. `break_even_requests()` tells you how many requests a trim needs to pay for itself. Summarizing is left to you: the library decides when and how much, not what the summary says.

## 4. Capability ledger

### The problem

Tool definitions come first in the request on most providers. Adding or removing a tool, an MCP server's tools, a skill, or a subagent type rewrites the start of the request and throws away the whole cached conversation. Many of these changes are hidden inside tool *descriptions*, such as a dispatcher tool that lists available subagents.

The obvious workaround, keeping the old tool list and adding a note at the end, can hurt quality: the model sees a removed tool at the top and a "removed" note at the bottom, and may still call it.

### How it works

The ledger records capability events for a session and decides, per event, how to express it in the next request, using the [support matrix](../support-matrix/) for the target provider, surface and model:

<p align="center"><img src="../docs/diagrams/png/ledger-decision.png" width="900" alt="How the stableprefix ledger expresses a capability change"></p>

`plan_next_request()` returns a `Plan`:

| Field | Used for |
|---|---|
| `tools` | The tool array to send. Stable between rebuilds and sorted by name. |
| `native_blocks` | Provider-native change messages (for example a `role: "system"` message with `tool_addition` / `tool_removal`). Append them to the history before the next user turn. |
| `notes` | Short `[harness] …` notes to put at the start of the next user message. Addition notes include the tool's input schema, so the model can actually call it. |
| `allowed_tools` | The set your executor must enforce: calls outside it are rejected, whatever the prompt says |
| `tool_choice` | Set when masking is used (OpenAI `allowed_tools`); send it as the request's `tool_choice` |
| `rebuild`, `reason` | `rebuild` is `True` when the prefix is rewritten on this request; `reason` says why. Tell your tracker or recorder it was planned. |
| `catalogs` | Current skills and subagents, to render into a `session` segment on a rebuild |
| `beta_headers` | Beta headers the native blocks need (Anthropic) |

### Policy configuration

```python
from stableprefix.ledger import CapabilityLedger, Policy

ledger = CapabilityLedger(
    ("anthropic", "vertex-google-managed", "claude-opus-5-5"),   # (provider, surface, model) from the support matrix
    policy=Policy(
        rebuild_on_removal=True,        # removals never leave a stale tool at the top
        max_pending_changes=3,          # set from cachebench tools.churn results
        use_native=True,                # native tool_addition / tool_removal where the matrix confirms it
        use_masking=True,               # OpenAI allowed_tools where the matrix confirms it
    ),
)

ledger.add_tools(core_tools)                          # initial set, before the first request
ledger.add_tools(maybe_later_tools, deferred=True)    # declared up front, surfaced later by reference
...
ledger.add_tools(mcp_server_tools)                    # MCP server connected mid-session
ledger.enable_tool("run_sql")                         # surface a deferred tool
ledger.remove_tool("write_file", reason="permission")
ledger.load_skill("sql-review", "Review SQL for correctness and performance.")
ledger.register_subagent("researcher", "Finds and summarises sources.")

plan = ledger.plan_next_request(now=time.time())
... send the request ...
ledger.mark_sent()                                    # after every request: drives rebase-point detection

state = ledger.to_dict()                              # persist with the session; CapabilityLedger.from_dict(state) to restore
```

Only a support-matrix value of `true` counts as supported. `false`, `"conflicting"` and unknown all fall back, so correctness never depends on an unverified feature.

Defaults are conservative. `rebuild_on_removal=True` always applies to `reason="permission"` and can't be turned off for it.

### Skills and subagents

The ledger treats skills and subagents as capabilities with stable **dispatch tools**. A dispatcher's description never contains the list of available items. Instead the list is delivered through native mechanisms where available, or a tail note, or a `list_*` tool. Changing which subagents exist then never touches the tool definitions.

### Rebase points

The ledger tracks when the provider cache is certainly cold: the time since the last request exceeds the measured TTL, compaction is running, a model or provider switch is happening, or the session is resuming. At those points it folds all pending changes into a clean prefix, drops the tail notes, and applies any pending renderer upgrade. These rewrites cost nothing extra, because the cache is already lost.

## 5. Session store

### The problem

Harnesses keep the live conversation in a fast store and the durable record elsewhere. When the fast copy is lost (TTL expiry, restart, another pod), the conversation is rebuilt from the durable record. If the rebuild differs by a single byte (field order, number formatting, a dropped provider block, regenerated tool-call IDs), the provider cache misses, even though it still holds a valid entry.

### How it works

- Each message is stored as its **rendered, canonical bytes**: exactly what was sent, not a re-derivable event.
- Each block stores a **chained hash**: `h[n] = sha256(h[n-1] || block[n])`.
- Loading a session recomputes the chain and **verifies** it before returning. A mismatch raises `RebuildDriftError`, or logs and falls back, depending on configuration.
- Writes go to the durable backend first, then the hot backend. Appends are idempotent by `(session_id, seq)`.
- Each session records a `renderer_version`. A renderer upgrade is applied only at a rebase point (see [capability ledger](#rebase-points)).

<p align="center"><img src="../docs/diagrams/png/session-store-sequence.png" width="900" alt="SessionStore load and append: hot hit, or durable read with hash-chain verification"></p>

### API sketch

```python
from stableprefix.store import SessionStore
from stableprefix.backends import RedisBackend, FirestoreBackend

store = SessionStore(
    hot=RedisBackend(url="redis://...", ttl_seconds=3900),   # ≥ longest provider TTL
    durable=FirestoreBackend(collection="sessions"),
    on_drift="raise",          # or "log_and_rerender"
)

history = store.load(session_id)            # verified, byte-exact blocks
...
store.append(session_id, [user_block, assistant_block, tool_result_block])
```

Backends are small interfaces (`get`, `append`, `read_range`). The core package ships with in-memory and file backends. Redis, Firestore and Postgres backends are optional extras.

### Limits

- The store guarantees identical bytes for what it stored. It cannot fix bytes that were already inconsistent before they reached it. The [layout check](#8-layout-check) covers that.
- Existing sessions stored only as events need a one-time migration: render them once, at a rebase point.

## 6. Warmth: TTL, keep-alive, fan-out

### The problem

A cache entry lives for its TTL after its last use. Pauses longer than that (a user reading, a test suite, an approval) re-write the whole prefix on the next request. And parallel requests that share a new prefix all pay the write, because an entry becomes readable only once the first response starts.

### How it works

- **`TTLAdvisor`** keeps the recent gaps between a session's requests and picks the TTL with the lowest expected cost, counting the first write at that TTL's price. It counts only real pauses (over 30 seconds by default). Apply its recommendation only when the cache is cold anyway: moving a warm prefix to a longer TTL writes it again.
- **`keepalive_worth(p_return, read, write)`**: one keep-alive read is worth it when the chance the user returns in the next window, times what a miss costs, beats the cost of the read.
- **`fanout(tasks, call)`** runs the first task alone until it signals its first token, then the rest in parallel, so they read the shared prefix instead of all writing it.

```python
from stableprefix import TTLAdvisor, fanout

ttl = TTLAdvisor.for_target(target)
...
if cache_is_cold:
    planner.cfg.stable_ttl = planner.cfg.history_ttl = ("1h" if ttl.recommend_at(now) == "1h" else None)
send(request)
ttl.observe(now)

reports = fanout(subtasks, lambda task, first_token: run_subagent(task, on_first_token=first_token.set))
```

## 7. Routing

### The problem

A prompt cache is local to where it was written: per organization or workspace, per region, per machine. Load balancing that sends each request of one conversation to a different region or account turns most requests into cold starts.

### How it works

- **`pick_endpoint(session_key, endpoints, healthy)`** uses rendezvous hashing: a session always maps to the same endpoint; when one goes down, only its sessions move, and they move back when it recovers.
- **`cache_key(*parts)`** gives a stable `prompt_cache_key` for a shared prefix; **`sharded_key(base, session_id, shards)`** spreads a very busy prefix over a few keys deterministically.
- **`failover_cost(prefix_tokens, read, write)`** is what moving a session costs, to weigh against waiting for the home endpoint.

```python
from stableprefix import pick_endpoint

region = pick_endpoint(session_id, ["eu-west", "us-east", "ap-south"], healthy=healthy_regions)
client = clients[region]
```

## 8. Layout check

### The problem

Most cache breaks are introduced by an ordinary code change: someone adds a date to the prompt, a library changes JSON key order, a new feature sets `tool_choice` per turn. The check catches them before the request is sent, in CI or in production.

### How it works

Rules on the request alone:

| Rule | Detects |
|---|---|
| `volatile-datetime` | Dates and times in tools or the system prompt |
| `volatile-id` | UUIDs, request or trace IDs, long random tokens in tools or the system prompt |
| `unsorted-tools` | Tool order differing from canonical order |
| `below-minimum` | Cacheable prefix smaller than the model's minimum, where nothing gets cached and no error is returned |

Rules that compare with the previous request (skipped when you pass `rebuild=True` for a planned rewrite):

| Rule | Detects |
|---|---|
| `stable-section-drift` | A tool, the system prompt or the model changed without a planned rebuild |
| `non-canonical-json` | The same tool serialized differently (key order or formatting drift) |
| `list-in-description` | A tool description changed while its name stayed the same, usually an embedded list |
| `param-change` | A cache-relevant setting changed (`tool_choice`, thinking, effort, …) |
| `history-rewrite` | Earlier messages changed instead of new ones being appended: the sliding-window mistake |

```python
from stableprefix import LayoutCheck

check = LayoutCheck(mode="warn", api="anthropic-messages")   # mode: "warn" | "raise" | "collect"
findings = check.run(request, previous=last_request, target=target, rebuild=plan.rebuild)
```

In CI, run the check over a recorded session and fail on any finding. In production, run it in `warn` mode.

## 9. Cache tracker

### The problem

Cache misses don't raise errors. Providers report usage in different field names and shapes. Native miss diagnostics exist only on some surfaces, and even then they name a section, not the specific tool or setting.

### How it works

For every request and response, the tracker:

1. **Normalizes usage** into cache read, cache write (per TTL), uncached input and output, using the same mapping as [cachebench METHOD §2.1](../cachebench/METHOD.md#21-usage-normalization).
2. **Hashes each section** and compares with the previous request of the same session and agent.
3. **Classifies any miss**: `planned`, `content` (something changed), `expiry` (the pause was longer than the TTL), `routing` (served from a different `route` than the previous request), `lookback` (the request grew by more blocks than the lookback window), or `provider` (nothing visible changed: eviction or a provider issue). The rules live in `stableprefix.attribution` and are the same ones cachebench uses, so production numbers and benchmark numbers agree.
4. **Names the likely source**: `capability`, `layout`, `params`, `history-rewrite`, `model`, `lifetime`, `routing`, `breakpoints`, `provider`, or `planned`; and for content misses, the first changed section, down to the individual tool.
5. **Computes the cost** of the miss compared with a full cache read, and includes the provider's own miss reason where the surface supports it.

```python
from stableprefix import CacheTracker

tracker = CacheTracker(target=target, sink="otel")   # or "jsonl:<path>", or a callback

record = tracker.observe(request, response, session_id=sid, agent_type="main",
                         preceding_event=event, rebuild=plan.rebuild, route=region)

if record.miss and record.miss.cause != "planned":
    log.warning("cache miss", source=record.miss.source, section=record.miss.section,
                cost=record.miss.extra_cost)
```

The tracker's JSONL output follows the cachebench run log format, so production logs can be scored with cachebench directly.

---

## Putting it together

```python
import time
from stableprefix import (CacheTracker, CapabilityLedger, ContextManager, ContextPolicy, LayoutCheck,
                          LayoutConfig, LayoutPlanner, Segment, SessionStore, TTLAdvisor, pick_endpoint,
                          turn_message)
from stableprefix.backends import PostgresBackend, RedisBackend
from stableprefix.context import message_tokens

target  = ("anthropic", "anthropic-api", "claude-opus-5-5")
store   = SessionStore(durable=PostgresBackend(DSN), hot=RedisBackend(url=REDIS_URL, ttl_seconds=3900))
ledger  = CapabilityLedger(target)
ledger.add_tools(CORE_TOOLS)
planner = LayoutPlanner(LayoutConfig.for_target(target))
ctx     = ContextManager(ContextPolicy(high_watermark=120_000, low_watermark=60_000))
ttl     = TTLAdvisor.for_target(target)
check   = LayoutCheck(mode="warn")
tracker = CacheTracker(target, sink="otel")
last_sent: dict[str, float] = {}

def run_turn(session_id: str, user_text: str, context: list[tuple[str, str]]):
    now = time.time()
    cold = now - last_sent.get(session_id, 0) > 300            # or read it from the tracker
    plan = ledger.plan_next_request(now=now)
    rebuild = plan.rebuild

    history = store.load(session_id)                           # byte-exact, verified
    decision = ctx.decide(message_tokens(history), cache_cold=cold)
    if decision.action == "trim":
        history, _, _ = ctx.apply(history, decision)
        store.rewrite(session_id, history)
        planner.reset()
        rebuild = True
    if cold:                                                   # change TTL only when it is free
        planner.cfg.stable_ttl = planner.cfg.history_ttl = ("1h" if ttl.recommend_at(now) == "1h" else None)

    if plan.native_blocks:
        store.append(session_id, plan.native_blocks)
    notes = "\n".join(plan.notes) + "\n\n" if plan.notes else ""
    store.append(session_id, [turn_message(notes + user_text, context)])   # per-turn context lives here

    while True:
        request = planner.build(
            model=target[2], tools=plan.tools, params={"max_tokens": 4096},
            segments=[Segment("instructions", SYSTEM_PROMPT, "global"),
                      Segment("session", render_catalogs(plan.catalogs), "session")],
            messages=store.load(session_id)).request
        check.run(request, previous=tracker.last_request(session_id), target=target, rebuild=rebuild)

        region = pick_endpoint(session_id, REGIONS, healthy=healthy_regions())
        response = clients[region].messages.create(**request, betas=plan.beta_headers).model_dump()
        tracker.observe(request, response, session_id=session_id, rebuild=rebuild)
        ledger.mark_sent()
        ttl.observe(time.time())
        last_sent[session_id] = time.time()
        rebuild = False                                        # only the first request of the turn rebuilds

        store.append(session_id, [{"role": "assistant", "content": response["content"]}])
        calls = [b for b in response["content"] if b["type"] == "tool_use"]
        if not calls:
            return response
        results = [execute(c) if c["name"] in plan.allowed_tools else reject(c) for c in calls]
        store.append(session_id, [{"role": "user", "content": results}])
```

Each part can be adopted on its own. A harness that only adds `CacheTracker` and `LayoutCheck` already gains visibility and prevention without changing how it builds requests. A complete, runnable harness built this way is in [`examples/toy_harness`](../examples/toy_harness/harness.py).

## Provider support

| Capability | Where it comes from |
|---|---|
| Request building (layout planner) | Anthropic Messages format. For OpenAI, use the ordering and per-turn context rules; breakpoints are automatic there. |
| Settings that invalidate | Per provider, from the support matrix (`request_params.invalidates_from`) |
| Native tool changes (`tool_addition` / `tool_removal`, by reference or by value) | Anthropic surfaces where the support matrix confirms them |
| Masking (`allowed_tools`) | OpenAI Responses, where the matrix confirms it |
| TTL options, prices, lookback, minimum size | Per provider, surface and model, from the support matrix |
| Request sections (for check and tracker) | Anthropic Messages, OpenAI Responses, OpenAI Chat Completions request formats |
| Usage normalization | Anthropic, Bedrock Converse, OpenAI Responses and Chat, Gemini, DeepSeek, OpenTelemetry attributes |

When a feature isn't supported on a surface, the library falls back along the chain **native → masking → note (additions only) → rebuild**. Rebuild is always correct, so correctness never depends on a provider feature.

## What it is not

- **Not a client or SDK wrapper.** You keep your provider client and your request format.
- **Not a proxy or gateway.** Nothing runs between you and the provider.
- **Not a summarizer.** The context manager decides when to trim and clears old tool results; writing summaries is up to you.
- **Not a response cache.** It never returns stored model answers.

## Dependencies

- Core: Python 3.10+, standard library only
- Optional extras: `stableprefix[redis]`, `stableprefix[firestore]`, `stableprefix[postgres]`, `stableprefix[otel]`

## How it is evaluated

stableprefix is scored with [cachebench](../cachebench/) like any other harness: a reference harness is run with and without it on all 22 scenarios, which cover every source of misses, and both cost and quality results are published. Policy defaults such as `max_pending_changes` and the watermarks are set from those results, per model, and documented with the run that justified them.

## Roadmap

- [x] Layout check and cache tracker
- [x] Session store with in-memory, file, Redis, Firestore and Postgres backends
- [x] Capability ledger: native changes (Anthropic), masking (OpenAI), notes, rebuilds, rebase points
- [x] Layout planner, settings guard, context manager, TTL advisor, fan-out, sticky routing
- [ ] Layout planner output for OpenAI Responses (explicit breakpoints and `prompt_cache_key`)
- [ ] Native tool changes for OpenAI Responses `additional_tools` once its shape is verified by a probe
- [ ] Gemini explicit-cache helpers (`cachedContents` lifecycle)
- [ ] Policy defaults tuned per model from cachebench runs against real providers
