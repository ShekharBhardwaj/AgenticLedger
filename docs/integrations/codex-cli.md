# Agentic Ledger + Codex CLI

Two routes for model calls; the proxy route captures full request/response bodies. Tool calls have their own route, at the end of this page.

## Route 1: proxy (recommended)

Start the proxy in front of OpenAI, then define a model provider with a
`base_url` of `http://localhost:8000/v1` in `~/.codex/config.toml` and select
it with `model_provider`. Every call is captured with prompts, tool calls,
and cost.

```bash
AGENTICLEDGER_UPSTREAM_URL=https://api.openai.com python -m agenticledger.proxy
```

## Route 2: OTel

Codex's `[otel]` section in `~/.codex/config.toml` can export telemetry.
Point it at the ledger's OTLP endpoint (`http://localhost:8000`) using the
JSON encoding. OTel-only capture is metadata-level (model, tokens, cost,
latency) - no message bodies.

## Tools through the ledger's tool gateway

Codex can also reach its tool servers through the ledger. The ledger
then decides each tool call by the agent's permissions and records it.
Set the gateway up first with the
[agent governance guide](../agent-governance.md), and issue the agent a
credential.

Point Codex at the gateway's address for the tool server, here one
named `browser`, in `~/.codex/config.toml`:

```toml
[mcp_servers.browser]
url = "http://localhost:8000/agents/mcp/browser"
bearer_token_env_var = "LEDGER_AGENT_TOKEN"
http_headers = { "x-agenticledger-session-id" = "mission-71" }
```

Put the agent credential in the `LEDGER_AGENT_TOKEN` environment
variable, so it stays out of the file. The `x-agenticledger-session-id`
header is optional. With it, the tool calls land in the same session as
the model calls that asked for them.

`codex exec` runs with nobody there to approve a tool call. In our
check it stopped with "MCP tool call requires approval" until the
server was marked as approved. To let it run unattended, add this line
to the server's section. The ledger still decides and records every
call:

```toml
default_tools_approval_mode = "approve"
```

Checked with Codex CLI 0.180 and a real browser tool server:

- **A refused call.** Codex tells the model "Access denied" and does
  not try again. The session stays open and later calls work.
- **A tool server that keeps a session.** Codex closes its session when
  it exits, and the tool server lets go of what it kept.
- **A session that has ended.** Codex starts a new one by itself, once,
  and sends the call again, without telling the model. For a browser
  that means a fresh, blank page. Keep `session_minutes` longer than
  the longest pause you expect inside one task.

## Guardrails

Budgets and loop detection apply on the proxy route:
`AGENTICLEDGER_BUDGET_DAILY=10.00`, `AGENTICLEDGER_LOOP_ACTION=block`.
