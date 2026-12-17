# Coming from Helicone or LangSmith

You already believe in LLM observability, so this page skips the pitch
and does the translation: what your current concepts are called here,
the two-line switch, what you gain, and honestly, what you lose.

## The two-line switch

**From Helicone** (you already route through a proxy, so this is a
base-URL swap):

```bash
agenticledger start
# wherever you set https://oai.helicone.ai/v1 or the Anthropic gateway:
export OPENAI_BASE_URL=http://localhost:8000/v1
export ANTHROPIC_BASE_URL=http://localhost:8000
```

Your API keys keep flowing through untouched, exactly as before; the
ledger never stores them. Requests now terminate their observability
hop on your machine instead of a vendor's.

**From LangSmith** (SDK tracing, so the switch is adding the proxy and
removing the tracer):

```bash
agenticledger start
export ANTHROPIC_BASE_URL=http://localhost:8000   # or OPENAI_BASE_URL
unset LANGCHAIN_TRACING_V2                         # optional; they can coexist
```

No SDK, no callbacks, no wrapper imports. If your stack emits
OpenTelemetry instead, point the OTLP exporter at the ledger and keep
your instrumentation: see the OTel section of the README.

## Concept map

| You say | The ledger says | Notes |
|---|---|---|
| Helicone custom properties | `x-agenticledger-*` headers | user, app, environment, agent name; all optional |
| Helicone sessions | sessions | auto-detected for Claude Code and friends, header-set otherwise |
| Helicone caching | your provider's caching | inspect provider cache usage and optionally enable [local semantic caching](intelligent-gateway.md#optional-semantic-caching) |
| LangSmith project | project | bind an app id and sessions file themselves |
| LangSmith trace / run tree | session, and its calls | reconstructed from the wire, no instrumentation |
| LangSmith monitoring dashboards | Reports | spend per day, model mix, latency percentiles, cache savings |
| rate limits / spend alerts | budgets and ceilings | enforced in the request path, not alerts after the fact |

## What you gain

- **Local-first.** Prompts, replies, and spend never leave your
  machine. There is no vendor copy of your traffic to think about.
- **Refusal, not just alerts.** Budgets, per-run cost ceilings, and a
  kill switch enforced by the proxy before a call reaches the
  provider. A dashboard can show you a runaway loop; only something in
  the request path can stop one.
- **Loop awareness.** Fresh-context loops are recognized, grouped,
  flagged when stuck, and priced per iteration; two runs diff side by
  side.
- **The cache audit.** The repeat-discount a run was eligible for and
  did not receive, with the reason and the one-line fix.

## What you lose, honestly

- **Evaluation workflows.** Use [datasets](evaluation-datasets.md) and
  [replay checks](replay-evaluation.md) to test saved examples. Keep any
  external annotation queues and prompt playgrounds you need.
- **Hosted team dashboards.** Your team operates its own dashboard.
  [Gateway team keys](intelligent-gateway.md#team-keys-and-provider-credentials)
  authorize relay traffic. Dashboard access uses separate credentials.
- **Cross-provider fallback and vendor-side caching.** The
  [intelligent gateway](intelligent-gateway.md) supports weighted model
  pools and fallbacks within the same upstream, plus an optional local
  semantic cache. Keep your existing provider gateway for failover across
  different hosts or credentials.

## Keeping both

Nothing about the ledger conflicts with SDK tracers: the proxy sits on
the wire while tracers sit in your code. Teams migrating gradually run
both for a week and compare numbers; if the ledger's costs disagree
with your provider bill, that is a bug we want reported.
