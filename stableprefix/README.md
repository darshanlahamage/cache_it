# stableprefix

**A small, low-dependency library that keeps an agent harness's request prefix stable, so provider prompt caches keep hitting without hurting the agent's behaviour.**

> **Status: v0.1, alpha.** Implemented and tested (Python 3.10+, no required dependencies). The API may still change before 1.0. The design follows the [design guide](../docs/design-guide.md), and the library is evaluated with [cachebench](../cachebench/): see the [example results](../examples/README.md).

```bash
pip install -e ./stableprefix              # from the repository root
pip install -e "./stableprefix[redis]"     # optional backends: redis, firestore, postgres; and otel
```

---

## What it guarantees

> **Same session state in → same request bytes out. New content is added at the end. The start of the request changes only when it must (for correctness) or when it is free (at a rebase point).**

Everything in the library serves that one guarantee. It is split into four parts that can be adopted independently.

## The four parts

| Part | Problem it solves | Adopt it if… |
|---|---|---|
| [**Session store**](#1-session-store) | Rebuilding a session from storage produces slightly different bytes, so a still-warm provider cache misses | You keep sessions in Redis, memory, Firestore, Postgres, or similar, and ever rebuild them |
| [**Capability ledger**](#2-capability-ledger) | Adding or removing tools, MCP servers, skills or subagents rewrites the start of the request | Users or the agent can change capabilities mid-session |
| [**Layout check**](#3-layout-check) | Timestamps, IDs, or unsorted lists leak into the cached part of the request | Always. This is the cheapest part to adopt. |
| [**Cache tracker**](#4-cache-tracker) | Cache misses are silent, and you can't tell what changed or what it cost | Always, and especially on surfaces without native cache diagnostics |

```mermaid
flowchart LR
  H["Harness turn"] --> CL["Capability ledger<br/>tools / skills / agents"]
  H --> SS["Session store<br/>exact history bytes"]
  CL --> R["Request assembly"]
  SS --> R
  R --> LC["Layout check"]
  LC --> P["Provider API"]
  P --> CT["Cache tracker"]
  CT --> SS
  CT --> O["Logs / metrics / CI"]

  classDef problem fill:#FAECE7,stroke:#D85A30,color:#712B13
  classDef req fill:#E6F1FB,stroke:#378ADD,color:#0C447C
  classDef part fill:#EEEDFE,stroke:#7F77DD,color:#3C3489
  classDef good fill:#E1F5EE,stroke:#1D9E75,color:#085041
  classDef neutral fill:#F1EFE8,stroke:#888780,color:#2C2C2A
  classDef decide fill:#FAEEDA,stroke:#BA7517,color:#633806
  classDef costly fill:#FCEBEB,stroke:#E24B4A,color:#791F1F
  class CL,SS,LC,CT part
  class H,R neutral
  class P req
  class O good
```

Request assembly stays in your harness. stableprefix gives you the pieces in a stable, verified form and checks the result. It never sends requests itself.

---

## 1. Session store

### The problem

Harnesses keep the live conversation in a fast store and the durable record elsewhere. When the fast copy is lost (TTL expiry, restart, another pod), the conversation is rebuilt from the durable record. If the rebuild differs by a single byte (field order, number formatting, a dropped provider block, regenerated tool-call IDs), the provider cache misses, even though it still holds a valid entry.

### How it works

- Each message is stored as its **rendered, canonical bytes**: exactly what was sent, not a re-derivable event.
- Each block stores a **chained hash**: `h[n] = sha256(h[n-1] || block[n])`.
- Loading a session recomputes the chain and **verifies** it before returning. A mismatch raises `RebuildDriftError`, or logs and falls back, depending on configuration.
- Writes go to the durable backend first, then the hot backend. Appends are idempotent by `(session_id, seq)`.
- Each session records a `renderer_version`. A renderer upgrade is applied only at a rebase point (see [capability ledger](#rebase-points)).

```mermaid
sequenceDiagram
  box rgb(241,239,232) Harness
    participant H as Harness
  end
  box rgb(238,237,254) stableprefix
    participant S as SessionStore
  end
  box rgb(230,241,251) Storage
    participant Hot as Hot backend
    participant Dur as Durable backend
  end
  H->>S: load(session_id)
  S->>Hot: get
  alt hit
    Hot-->>S: blocks + head hash
  else miss
    S->>Dur: read blocks in order
    Dur-->>S: blocks + hash chain
    rect rgb(250,238,218)
      S->>S: verify chain
    end
    S->>Hot: warm
  end
  S-->>H: verified blocks
  H->>S: append(session_id, new_blocks)
  S->>Dur: write (idempotent)
  S->>Hot: write
```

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

- The store guarantees identical bytes for what it stored. It cannot fix bytes that were already inconsistent before they reached it. The [layout check](#3-layout-check) covers that.
- Existing sessions stored only as events need a one-time migration: render them once, at a rebase point.

---

## 2. Capability ledger

### The problem

Tool definitions come first in the request on most providers. Adding or removing a tool, an MCP server's tools, a skill, or a subagent type rewrites the start of the request and throws away the whole cached conversation. Many of these changes are hidden inside tool *descriptions*, such as a dispatcher tool that lists available subagents.

The obvious workaround, keeping the old tool list and adding a note at the end, can hurt quality: the model sees a removed tool at the top and a "removed" note at the bottom, and may still call it.

### How it works

The ledger records capability events for a session and decides, per event, how to express it in the next request, using the [support matrix](../support-matrix/) for the target provider, surface and model:

```mermaid
flowchart TD
  E["Capability event"] --> N{"Native positional change<br/>supported here?"}
  N -- yes --> NAT["Emit native block<br/>(tool_addition / tool_removal)"]
  N -- no --> M{"Masking<br/>supported?"}
  M -- yes --> MASK["Keep tool declared,<br/>update allowed_tools"]
  M -- no --> K{"Removal or<br/>permission downgrade?"}
  K -- yes --> RB["Rebuild prefix now"]
  K -- no --> NOTE["Tail note with schema +<br/>enable in executor"]
  NOTE --> TH{"Pending changes<br/>> max_pending?"}
  TH -- yes --> RB2["Rebuild prefix"]
  TH -- no --> KEEP["Keep prefix"]
  NAT --> KEEP
  MASK --> KEEP

  classDef problem fill:#FAECE7,stroke:#D85A30,color:#712B13
  classDef req fill:#E6F1FB,stroke:#378ADD,color:#0C447C
  classDef part fill:#EEEDFE,stroke:#7F77DD,color:#3C3489
  classDef good fill:#E1F5EE,stroke:#1D9E75,color:#085041
  classDef neutral fill:#F1EFE8,stroke:#888780,color:#2C2C2A
  classDef decide fill:#FAEEDA,stroke:#BA7517,color:#633806
  classDef costly fill:#FCEBEB,stroke:#E24B4A,color:#791F1F
  class E neutral
  class N,M,K,TH decide
  class NAT,MASK,NOTE part
  class RB,RB2 costly
  class KEEP good
```

`plan_next_request()` returns a `Plan`:

| Field | Used for |
|---|---|
| `tools` | The tool array to send. Stable between rebuilds and sorted by name. |
| `native_blocks` | Provider-native change messages (for example a `role: "system"` message with `tool_addition` / `tool_removal`). Append them to the history before the next user turn. |
| `notes` | Short `[harness] …` notes to put at the start of the next user message. Addition notes include the tool's input schema, so the model can actually call it. |
| `allowed_tools` | The set your executor must enforce: calls outside it are rejected, whatever the prompt says |
| `tool_choice` | Set when masking is used (OpenAI `allowed_tools`); send it as the request's `tool_choice` |
| `rebuild`, `reason` | `rebuild` is `True` when the prefix is rewritten on this request; `reason` says why. Tell your tracker or recorder it was planned. |
| `catalogs` | Current skills and subagents, to render into the session-context tier on a rebuild |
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

---

## 3. Layout check

### The problem

The most common cache break is a value that changes every request, placed where it invalidates everything after it. Typical culprits are dates, request IDs, sampled examples, and tool lists in discovery order.

### How it works

Before a request is sent, the check scans the **stable sections** (tools, system prompt, session context) for known problems:

| Rule | Detects |
|---|---|
| `volatile-datetime` | Dates and times in stable sections |
| `volatile-id` | UUIDs, request or trace IDs, long random tokens |
| `unsorted-tools` | Tool order differing from canonical order |
| `non-canonical-json` | The same tool serialized differently than in the previous request (key order or formatting drift) |
| `list-in-description` | Tool descriptions whose content changed while the tool name stayed the same, usually an embedded list |
| `below-minimum` | Cacheable prefix smaller than the model's minimum cache size, where nothing gets cached and no error is returned |
| `stable-section-drift` | A stable section's hash changed since the previous request without a planned rebuild |

```python
from stableprefix.check import LayoutCheck

check = LayoutCheck(mode="warn", api="anthropic-messages")   # mode: "warn" | "raise" | "collect"
findings = check.run(request, previous=last_request, target=target, rebuild=plan.rebuild)
```

In CI, run the check over a recorded session and fail on any finding. In production, run it in `warn` mode.

---

## 4. Cache tracker

### The problem

Cache misses don't raise errors. Providers report usage in different field names and shapes. Native miss diagnostics exist only on some surfaces, and even then they name a section (for example "tools changed"), not the specific tool.

### How it works

For every request and response, the tracker:

1. **Normalizes usage** into cache read, cache write (per TTL), uncached input and output, using the same mapping as [cachebench METHOD §2.1](../cachebench/METHOD.md#21-usage-normalization).
2. **Hashes each section** and compares the hashes with the previous request in the same session and agent.
3. **Classifies any miss** as planned, expiry, content or provider, and attributes content misses to the first changed section, down to the individual tool.
4. **Computes the cost** of the miss compared with a full cache read.
5. **Includes the provider's own miss reason** where the surface supports it.

```python
from stableprefix.track import CacheTracker

tracker = CacheTracker(target=target, sink="otel")   # or "jsonl", or a callback

record = tracker.observe(request, response, session_id=sid, agent_type="main",
                         preceding_event=event, rebuild=plan.rebuild)

if record.miss and record.miss.cause == "content":
    log.warning("cache break", section=record.miss.section, cost=record.miss.extra_cost)
```

The tracker's JSONL output follows the cachebench run log format, so production logs can be scored with cachebench directly.

---

## Putting it together

```python
import time
from stableprefix import CacheTracker, CapabilityLedger, LayoutCheck, SessionStore
from stableprefix.backends import PostgresBackend, RedisBackend

target  = ("anthropic", "anthropic-api", "claude-opus-5-5")
store   = SessionStore(durable=PostgresBackend(DSN), hot=RedisBackend(url=REDIS_URL, ttl_seconds=3900))
ledger  = CapabilityLedger(target)
ledger.add_tools(CORE_TOOLS)
check   = LayoutCheck(mode="warn")
tracker = CacheTracker(target, sink="otel")

def run_turn(session_id: str, user_text: str):
    plan = ledger.plan_next_request(now=time.time())
    if plan.native_blocks:
        store.append(session_id, plan.native_blocks)          # part of the conversation from now on
    notes = "\n".join(plan.notes) + "\n\n" if plan.notes else ""
    store.append(session_id, [{"role": "user", "content": notes + user_text}])

    while True:
        request = {
            "model": target[2],
            "tools": plan.tools,                              # stable; cache_control on the last one
            "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            "messages": with_breakpoint_on_last_block(store.load(session_id)),   # byte-exact, verified
            "max_tokens": 4096,
        }
        if plan.tool_choice:
            request["tool_choice"] = plan.tool_choice
        check.run(request, previous=tracker.last_request(session_id), target=target, rebuild=plan.rebuild)

        response = client.messages.create(**request, betas=plan.beta_headers).model_dump()
        tracker.observe(request, response, session_id=session_id, rebuild=plan.rebuild)
        ledger.mark_sent()
        plan.rebuild = False                                  # only the first request of the turn rebuilds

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
| Native tool changes (`tool_addition` / `tool_removal`, by reference or by value) | Anthropic surfaces where the support matrix confirms them |
| Masking (`allowed_tools`) | OpenAI Responses, where the matrix confirms it |
| Notes, rebuilds, rebase points | Every provider |
| Request sections (for check and tracker) | Anthropic Messages, OpenAI Responses, OpenAI Chat Completions request formats |
| Usage normalization | Anthropic, Bedrock Converse, OpenAI Responses and Chat, Gemini, DeepSeek, OpenTelemetry attributes |

When a feature isn't supported on a surface, the library falls back along the chain **native → masking → note (additions only) → rebuild**. Rebuild is always correct, so correctness never depends on a provider feature.

## What it is not

- **Not a client or SDK wrapper.** You keep your provider client and your request format.
- **Not a proxy or gateway.** Nothing runs between you and the provider.
- **Not a context manager.** It doesn't decide what to compact or summarize. It tells you when doing so is free (rebase points).
- **Not a response cache.** It never returns stored model answers.

## Dependencies

- Core: Python 3.10+, standard library only
- Optional extras: `stableprefix[redis]`, `stableprefix[firestore]`, `stableprefix[postgres]`, `stableprefix[otel]`

## How it is evaluated

stableprefix is scored with [cachebench](../cachebench/) like any other harness: a reference harness is run with and without it on every v0 scenario, and both cost and quality results are published. Policy defaults such as `max_pending_changes` are set from those results, per model, and documented with the run that justified them.

## Roadmap

- [x] Layout check and cache tracker
- [x] Session store with in-memory, file, Redis, Firestore and Postgres backends
- [x] Capability ledger: native changes (Anthropic), masking (OpenAI), notes, rebuilds, rebase points
- [ ] Native tool changes for OpenAI Responses `additional_tools` once its shape is verified by a probe
- [ ] Gemini explicit-cache helpers (`cachedContents` lifecycle)
- [ ] Policy defaults tuned per model from cachebench runs against real providers
