# Agentic Ledger + opencode

opencode supports a per-provider `baseURL` override, which is all the ledger
needs to record supported calls.

## Setup

Start the proxy with automatic routing for OpenAI and Anthropic.

```bash
AGENTICLEDGER_HOST=127.0.0.1 agenticledger start
```

In `opencode.json`, point the provider at the proxy:

```json
{
  "provider": {
    "anthropic": {
      "options": { "baseURL": "http://localhost:8000" }
    }
  }
}
```

For OpenAI, use `http://localhost:8000/v1`. For other compatible providers,
also [set the proxy upstream](../../README.md#how-it-works) before sending requests.

## What you get

- Captured calls in the dashboard at `http://localhost:8000` with tokens, estimated cost,
  latency, tool calls, and thread stitching (step numbers, parent links).
- Budgets: `AGENTICLEDGER_BUDGET_DAILY=10.00` hard-stops spend at the proxy.
- Loop runs: wrap repeated opencode invocations with
  `agenticledger run --max-iterations N -- opencode run "..."` for per-iteration
  cost and stuck-loop detection.

## Attribution

opencode traffic groups by inferred session. For explicit grouping, use
path-segment attribution in the baseURL, no headers needed:

```
http://localhost:8000/r/<run-name>/1
```

Tools that read `OPENAI_BASE_URL`/`ANTHROPIC_BASE_URL` from the environment
don't need the URL surgery - `agenticledger run <name> -- <command>` sets it
for them, and `--project <p>` files the run as it starts. opencode reads its
baseURL from config, so the explicit form above is the one that applies here.
