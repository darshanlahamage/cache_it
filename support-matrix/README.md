# Support matrix

**A machine-readable record of which prompt-caching features each provider, API surface and model supports, with sources and dates.**

The same model behaves differently depending on where you call it. Claude through the Anthropic API, Amazon Bedrock, and Google Cloud Vertex AI differ in which caching features they accept, which request fields they reject, how caches are isolated, and how usage is reported. These differences are scattered across documentation sites, issue trackers and changelogs, and they change with every model generation.

This matrix collects them in one place, so that code (like [stableprefix](../stableprefix/) and [cachebench](../cachebench/)) and people can check instead of guess.

> **Seed data.** The current entries were compiled in November 2026 from provider documentation and public issue reports. None have been probed yet (`measured_expiry_seconds` is `null` everywhere). Treat them as a starting point and verify any value you rely on.

---

## Files

| File | Purpose |
|---|---|
| [`matrix.json`](matrix.json) | The data |
| [`schema.json`](schema.json) | JSON Schema for validating entries |

## How an entry is organized

Each entry covers one **provider + surface + model family**:

```text
entry
├── provider, surface, models
├── prompt_cache       activation, breakpoints, minimum size, lookback window, TTLs and prices
│                      (with per-model read prices), isolation scope, rate-limit treatment,
│                      measured expiry
├── request_params     which request settings invalidate which part of the cache
├── routing            cache key parameter, isolation scope, per-key traffic hint
├── tool_changes       add by reference / by value, remove, masking, beta headers
├── diagnostics        whether the provider reports why a cache missed
├── usage_fields       where cache reads, writes and uncached input are reported
├── notes              anything that doesn't fit a field
└── sources            every claim traceable to a URL and a date
```

### Support values

Fields that describe support use four values:

| Value | Meaning |
|---|---|
| `true` | Confirmed supported |
| `false` | Confirmed not supported, or rejected with an error |
| `"conflicting"` | Sources disagree. See `notes`, and probe before relying on it. |
| `null` | Unknown |

`"conflicting"` exists because real-world reports often disagree with documentation. Recording that honestly is more useful than picking one side.

### Surfaces

A **surface** is where the model is served, not who made it. Surfaces are kept separate even for the same model:

| Surface ID | Meaning |
|---|---|
| `anthropic-api` | Claude via Anthropic's own API |
| `bedrock` | Claude via Amazon Bedrock |
| `vertex-google-managed` | Claude via Google Cloud Vertex AI, operated by Google |
| `vertex-anthropic-managed` | Claude on Google Cloud, operated by Anthropic (differs from the above) |
| `openai-responses` | OpenAI Responses API |
| `openai-chat-completions` | OpenAI Chat Completions API |

## Using it

```python
import json

matrix = json.load(open("support-matrix/matrix.json"))

def lookup(provider, surface, model):
    for e in matrix["entries"]:
        if e["provider"] == provider and e["surface"] == surface and \
           (model in e["models"] or "*" in e["models"]):
            return e
    return None

e = lookup("anthropic", "bedrock", "claude-opus-5-5")
if e["tool_changes"]["remove"] is True:
    ...   # use native tool_removal
else:
    ...   # fall back: rebuild the prefix
```

Code should treat `"conflicting"` and `null` the same as `false` unless a recent probe says otherwise. That way, correctness never depends on an unverified feature.

## Probes

Documentation lags behind behaviour, so the matrix is kept honest by [`probes/probe.py`](probes/probe.py). Each probe sends a few small requests to one surface and records what actually happened, with a date. A probe costs cents.

```bash
ANTHROPIC_API_KEY=... python probes/probe.py --surface anthropic-api --model claude-opus-5-5 all

VERTEX_TOKEN=$(gcloud auth print-access-token) python probes/probe.py --surface vertex \
  --project MY_PROJECT --region global --model claude-opus-5-5 tool_change_ref tool_removal diagnostics

python probes/probe.py --surface bedrock --region us-east-1 --model BEDROCK_MODEL_ID top_level_cache   # needs boto3
```

The output is JSON, ready to cite as a source with `"kind": "probe"`. `all` runs every probe except `expiry_curve`, which waits several minutes per gap and is opt-in. The probes are tested offline against cachebench's simulated provider (`tests/test_probes.py`).

| Probe | What it checks |
|---|---|
| `min_prefix` | The smallest prefix that produces a cache hit for a model |
| `top_level_cache` | Whether top-level automatic caching is accepted or rejected |
| `tool_change_ref` / `tool_change_value` / `tool_removal` | Whether each tool-change form is accepted, and whether the cache survives it |
| `diagnostics` | Whether the miss-reason request field is accepted and populated |
| `expiry_curve` | Hit rate after idle gaps of increasing length, measuring the real expiry rather than the documented one |
| `isolation` | Whether two separate keys or workspaces share a cache (planned) |

Probe results are stored as sources with `"kind": "probe"`. They take precedence over documentation when the two disagree.

## Contributing an entry or a correction

1. Edit `matrix.json`. Every changed claim needs a source with a URL and a `checked_on` date.
2. Validate against `schema.json`.
3. In the pull request, say whether the change comes from documentation, an issue report, or your own probe run. For probe runs, include the request and response summary, with keys removed.

Contributions for surfaces the maintainers can't access (Azure, Foundry, regional endpoints, self-hosted engines) are especially welcome.
