<p align="left"><img src="https://raw.githubusercontent.com/ShekharBhardwaj/AgenticLedger/main/docs/raccoon.svg" alt="" width="66" height="66"></p>

# Agentic Ledger

[![CI](https://github.com/ShekharBhardwaj/AgenticLedger/actions/workflows/ci.yml/badge.svg)](https://github.com/ShekharBhardwaj/AgenticLedger/actions/workflows/ci.yml)
[![CodeQL](https://github.com/ShekharBhardwaj/AgenticLedger/actions/workflows/codeql.yml/badge.svg)](https://github.com/ShekharBhardwaj/AgenticLedger/actions/workflows/codeql.yml)
[![PyPI](https://img.shields.io/pypi/v/agentic-ledger)](https://pypi.org/project/agentic-ledger/)
[![Python versions](https://img.shields.io/pypi/pyversions/agentic-ledger)](https://pypi.org/project/agentic-ledger/)
[![Docker](https://img.shields.io/badge/docker-ghcr.io-blue)](https://ghcr.io/shekharbhardwaj/agentic-ledger)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/LICENSE)
[![MCP server on Glama](https://glama.ai/mcp/servers/ShekharBhardwaj/AgenticLedger/badges/score.svg)](https://glama.ai/mcp/servers/ShekharBhardwaj/AgenticLedger)
[![BYOAIK status](https://qhfc1deef2.execute-api.us-east-1.amazonaws.com/tools/agentic-ledger/badge.svg)](https://www.byoaik.com/tools/agentic-ledger/)

Trace AI agent calls, inspect tool use and work out spend from recorded token usage. The dashboard and API read from your own SQLite or Postgres database.

[Website](https://agentic-ledger.dev) · [Integrations](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/README.md) · [Deployment](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/deployment.md) · [Architecture](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/ARCHITECTURE.md)

**Try the managed gateway.** [Walk through a simulated provider outage, a blocked prompt and an automatic trial rollback](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/managed-gateway.md). The demo includes Support and Finance, separate budgets and a deliberately incorrect answer. No provider credentials are needed.

**Giving agents tools?** The [tool gateway](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md) checks each agent's credential, allows or refuses each tool call by lists or by rules on roles and attributes, passes an allowed call to your tool server, and [records what went in and what came back](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md#the-record-of-each-tool-call). It is off until you configure it. It runs command-line tool servers, turns [OpenAPI files into tools](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md#tools-from-an-openapi-file), offers them all at one address, and [holds back a tool that changed after you approved it](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md#tools-that-change-after-they-were-approved). Bring your existing `.mcp.json` with `agenticledger agents import`.

**Agents reading files with keys in them?** [Guardrails](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/guardrails.md) replace secrets before a call leaves your machine and put them back in the answer, so the agent still works.

**New to the dashboard?** [Try the support desk demo](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/dashboard.md#try-the-support-desk-demo) with simulated replies, or [find a task](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/dashboard.md#find-a-task) in your own ledger.

## Quick Start

### Record a trace without an API key

Install with [uv](https://docs.astral.sh/uv/) and start the background service on this machine. [Other install options](#other-install-options) include pip, pipx and Docker.

```bash
uv tool install agentic-ledger
agenticledger start
```

Check storage, then send a synthetic tool event. This example only writes to the local ledger. It needs neither Claude Code nor a file named `demo.txt`.

```bash
curl -fsS http://127.0.0.1:8000/readyz
curl -fsS http://127.0.0.1:8000/v1/hooks/claude-code \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"ledger-demo","hook_event_name":"PostToolUse","tool_name":"Read","tool_input":{"file_path":"demo.txt"},"tool_response":"hello"}'
curl -fsS http://127.0.0.1:8000/api/sessions/ledger-demo/events
```

Look for `"store":"ok"` and a `Read` event. Open [ledger-demo in Traces](http://127.0.0.1:8000/app#/traces/ledger-demo) to see the tool step. Expect zero model calls because this example never contacts a provider.

Use `agenticledger status` and `agenticledger logs` to check the service. Leave it running for the next step, then use `agenticledger stop` when finished.

### Send a model request

Choose one example and run it in your Python client environment. These requests use **your provider key and may incur charges**. By default the ledger stores prompts and replies. See [capture controls](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/deployment.md#protect-the-data-you-capture) before sending sensitive data.

**[OpenAI Python SDK](https://github.com/openai/openai-python)**: Install with `python -m pip install -U openai` and set `OPENAI_API_KEY` in your environment. Include `/v1` in the base URL.

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    default_headers={"x-agenticledger-session-id": "hello-openai"},
)
response = client.responses.create(model="gpt-5-mini", input="Reply with the word ready.")
print(response.output_text)
```

**[Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python)**: Install with `python -m pip install -U anthropic` and set `ANTHROPIC_API_KEY` in your environment. The SDK adds `/v1` itself.

```python
from anthropic import Anthropic

client = Anthropic(
    base_url="http://127.0.0.1:8000",
    default_headers={"x-agenticledger-session-id": "hello-anthropic"},
)
response = client.messages.create(
    model="claude-haiku-4-5",
    max_tokens=32,
    messages=[{"role": "user", "content": "Reply with the word ready."}],
)
print(response.content[0].text)
```

Inspect [hello-openai](http://127.0.0.1:8000/app#/traces/hello-openai) or [hello-anthropic](http://127.0.0.1:8000/app#/traces/hello-anthropic). Reuse the session ID to group related calls. Check the model, response, latency and reported usage. Costs depend on token counts and [pricing](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/pricing.md). Unknown prices stay unpriced, and provider discounts or fees can change your bill.

## How it works

Point the client at the proxy and keep its provider credentials. Leave both `AGENTICLEDGER_UPSTREAM_URL` and `[proxy] upstream_url` unset for automatic routing. One proxy handles both SDKs.

| Supported JSON POST paths | Default destination |
|---|---|
| `/v1/chat/completions`, `/v1/completions`, `/v1/responses` | OpenAI |
| `/v1/messages`, `/v1/messages/count_tokens` | Anthropic |

The same calls are also recorded at the other addresses gateways serve them at: without `/v1`, under `openai/` or `anthropic/`, and as `/engines/<model>/...`. Other paths such as `GET /v1/models`, embeddings and images pass through without a record, so budgets, rate limits and lists do not apply to them. Stop all calls refuses every POST while it is on. [Azure OpenAI](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/azure-openai.md) needs a resource URL. [AWS Bedrock](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/bedrock.md) has separate signing and gateway settings. Hooks add events, and OTLP can supply metadata without message bodies.

**Using a gateway or local model?** Set an explicit upstream to direct both SDKs to that server. The proxy appends the request path, so use the gateway root (including any prefix like OpenRouter's `/api`). For LiteLLM on port 4000, restart the service with the gateway URL.

```bash
agenticledger stop
AGENTICLEDGER_UPSTREAM_URL=http://127.0.0.1:4000 agenticledger start
```

Keep the client pointed at the ledger and use the gateway's key and model name. To restore automatic routing, remove any upstream setting and restart. If the URL came from TOML, run `agenticledger config unset proxy.upstream_url`.

For agent setup, try `agenticledger connect claude-code` (also `bmad` or `openclaw`), the [migration guide](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/migrating.md) or [proxy chaining](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/chaining.md).

## Other install options

Pick **one** way to run the proxy on port 8000.

**Python 3.10+**: Use `pipx install agentic-ledger` followed by the same start command as above, or install in a virtual environment.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -U agentic-ledger
agenticledger start
```

**Docker**: The image includes the Postgres driver and OpenTelemetry extra. Publish only on loopback and keep SQLite in a named volume. Docker can forward requests from a bridge address, so generate a dashboard key even for local use.

```bash
export AGENTICLEDGER_API_KEY="$(openssl rand -hex 32)"
docker run -d --name agenticledger -p 127.0.0.1:8000:8000 \
  -e AGENTICLEDGER_API_KEY \
  -v agenticledger-data:/data \
  ghcr.io/shekharbhardwaj/agentic-ledger:latest
```

In a private terminal, display the key with `printf '%s\n' "$AGENTICLEDGER_API_KEY"`. Open the [dashboard](http://127.0.0.1:8000/app), select the key icon, paste it and choose **Save**. Send the [synthetic tool event](#record-a-trace-without-an-api-key) as above. For the final API read, include the key in the same shell.

```bash
curl -fsS -H "x-agenticledger-api-key: $AGENTICLEDGER_API_KEY" \
  http://127.0.0.1:8000/api/sessions/ledger-demo/events
```

**Storage and upgrades.**

- The native commands `start`, `serve` and `mcp` use `~/.agenticledger/agenticledger.db` unless you name a database. Docker uses `/data/agenticledger.db`. `agenticledger start` prints the database it opened.
- Upgrading with a relative `db` path in a config file? A database with that name that already exists in the folder you start from stays in use, and the ledger prints the command that makes the choice permanent.
- Upgrading with an `agenticledger.db` in a working folder and no database configured? `serve` and `mcp` keep using it while `~/.agenticledger/agenticledger.db` does not exist or holds no records. When both hold records they use the home one and say that the local file is not in use.
- To remove any doubt, set an absolute path such as `AGENTICLEDGER_DSN=sqlite:////srv/ledger/agenticledger.db`.
- Changing the location never moves existing history.

**Upgrading from a version that other machines could reach?** A native ledger now listens on this machine only (`127.0.0.1`). To open it to your network again, run `agenticledger config set proxy.host 0.0.0.0`, then `agenticledger stop && agenticledger start`. Or, with no terminal: open the dashboard, go to Settings, Configuration, change **listening on** and press **Restart now**. See [where the ledger listens](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/deployment.md#where-the-ledger-listens).

For Postgres, install `agentic-ledger[postgres]` in the proxy environment and set `AGENTICLEDGER_DSN` before starting. See [Compose, Postgres and upgrades](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/deployment.md#installation-and-storage) for commands and backup steps.

## Dashboard

Open the [dashboard](http://127.0.0.1:8000/app) on your running proxy. It updates as calls arrive. Select the information icon and **Dashboard guide** for help inside the app.

| I want to… | Start here |
| --- | --- |
| Find a slow, costly or flagged run | **Runs** → open the run → select an iteration |
| Inspect an answer or tool call | **Traces** → choose a conversation → **Calls** |
| See how another model answers | **Traces** → **Compare models** → [review the cost and inputs](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/replay-evaluation.md) |
| Test answers against known facts | **Evaluations** → [verify cases and replay a dataset](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/evaluation-datasets.md) |
| Find a cheaper model that passes my checks | **Savings** → [estimate a trial](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/cost-optimization.md) |
| Understand recorded costs by model, project or team | **Reports** |
| Try managed providers and a virtual key | **Overview** → [managed chat](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/managed-gateway.md#configure-your-own-provider) |
| Simulate a text policy and inspect interventions | **Security** → [policies and trials](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/managed-gateway.md#policies-and-trials) |
| Split traffic, add fallbacks or roll back a change | **Gateway** → [try the routing demo](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/intelligent-gateway.md#try-the-simulated-support-desk) |
| Issue a team key and set its spending limit | **Gateway** → **Team keys** |
| Give agents tools and decide who may call what | **Settings** → **Agent permissions** → [configure a gateway](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md#configure-a-gateway) |
| See what a tool call sent and what came back | **Traces** → choose a conversation → **Timeline** → [the record of each tool call](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md#the-record-of-each-tool-call) |
| Check access, approvals or configuration | **Settings** → [choose a section](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/dashboard.md#manage-the-ledger) |

Press **⌘K** or **Ctrl+K** to find pages, runs, traces, agents and recorded calls. Try `approvals`, `project:demo model:sonnet timeout` or `run:nightly agent:planner`.

**Start without provider charges.** The [support desk walkthrough](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/dashboard.md#try-the-support-desk-demo) uses simulated models. On your own ledger, reading saved results and estimating costs sends no new model requests. Starting a live replay sends recorded inputs to the selected provider and can incur charges.

### Detailed guides

- [Dashboard walkthrough, controls and troubleshooting](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/dashboard.md)
- [Compare several models](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/replay-evaluation.md#compare-two-models-together), [set acceptance thresholds](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/replay-evaluation.md#set-acceptance-thresholds), [review answer quality](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/answer-reviews.md) and [check releases in CI](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/regression-testing.md)
- [Configure model routing and fallbacks](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/intelligent-gateway.md), [give agents tools through the tool gateway](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md) and [review approvals and budgets](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/enterprise-governance.md)
- [Manage tenants and usage statements](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/commercial-platform.md) and [deploy an active proxy and standby](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/tenant-clusters.md)

---

## Configuration

Run `agenticledger init` to write a commented `agenticledger.toml` template.
This example keeps automatic routing and the default database location.

```toml
[proxy]
host = "127.0.0.1"
port = 8000
# upstream_url = "http://127.0.0.1:4000"  # optional gateway

[keys]
# Uncomment after creating private key files (chmod 600).
# api_key_file = "~/.agenticledger/api.key"
# ingest_key_file = "~/.agenticledger/ingest.key"

[budgets]
daily = 25.0    # daily ceiling in USD
session = 5.0  # per-session ceiling in USD
```

1. The first file found wins. The ledger checks `AGENTICLEDGER_CONFIG`,
   `./agenticledger.toml` and `~/.agenticledger/config.toml` in that order.
   Check with `agenticledger config path`. The database is the one exception:
   if the file in use sets no `db`, the `db` in `~/.agenticledger/config.toml`
   is used, so a project file does not move you to an empty database.
   A relative SQLite path in a config file starts from that file's folder.
   A relative path in `AGENTICLEDGER_DSN` starts from the folder you run the
   command in. If a database with that relative name already exists in the
   folder you start from, it stays in use and the ledger prints the command
   that pins it. [Details](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/deployment.md#installation-and-storage).
2. Environment variables override individual settings. For example,
   `AGENTICLEDGER_PORT=9000 agenticledger start` uses port 9000 for that run.
3. Restart after changes. Use `agenticledger stop` followed by
   `agenticledger start` from the same directory with any required environment variables.

Most settings in the [environment-variable reference](#configuration-reference)
below have a named key in the config file; the `[env]` section sets any
`AGENTICLEDGER_*` variable that has no named key, exactly as written.

---

## Providers, step by step

Start with the [quick start](#quick-start). For clients that read their base URL
from the environment, set the matching variable in your agent's shell and
keep your usual provider API key.

```bash
export OPENAI_BASE_URL=http://127.0.0.1:8000/v1
export ANTHROPIC_BASE_URL=http://127.0.0.1:8000
```

With automatic routing, calls go to OpenAI and Anthropic respectively.
For a compatible third-party service, set the proxy's upstream to that
service before sending its credentials. Make one call and check
[Traces](http://127.0.0.1:8000/app#/traces).

**AWS Bedrock (direct capture)**

1. Give the ledger AWS credentials of its own through the standard chain
   (env vars, `~/.aws` profile, or an instance role) scoped to
   `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream`,
   then install the extra and restart:
   ```bash
   pip install "agentic-ledger[bedrock]"
   agenticledger stop && agenticledger start
   ```
2. In **Settings → Configuration**, the Bedrock row should read "signing as
   the ledger in <your region>".
3. Point the client at the proxy - Claude Code:
   ```bash
   export CLAUDE_CODE_USE_BEDROCK=1
   export ANTHROPIC_BEDROCK_BASE_URL=http://localhost:8000
   ```
   boto3: `boto3.client("bedrock-runtime", endpoint_url="http://localhost:8000")`.
4. Make a call; it appears with an orange B mark. The ledger strips the
   caller's identity and re-signs with its own credentials. It does that
   without a key only for a caller on its own machine, reached as
   `localhost` or `127.0.0.1`. Any other caller, including an agent calling
   a ledger in Docker, sends an ingest key or team card in
   `x-agenticledger-ingest-key`. Full guide:
   [docs/integrations/bedrock.md](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/bedrock.md).

**AWS Bedrock through a company gateway**

Many companies front Bedrock with a gateway that does the authentication itself; Claude Code is then configured with `CLAUDE_CODE_SKIP_BEDROCK_AUTH=1` and `ANTHROPIC_BEDROCK_BASE_URL` pointing at the gateway, usually from a managed settings file. The ledger sits in front of that gateway and forwards each call exactly as the agent sent it, headers included: no signing, no AWS credentials on your side.

1. Tell the ledger where the gateway is (the host `ANTHROPIC_BEDROCK_BASE_URL` pointed at before):
   ```bash
   agenticledger config set proxy.bedrock_gateway_url https://bedrock-gateway.company.example
   agenticledger stop && agenticledger start
   ```
2. Point Claude Code at the ledger instead: `ANTHROPIC_BEDROCK_BASE_URL=http://localhost:8000`. If that value lives in the IT-managed settings file (`/Library/Application Support/ClaudeCode/managed-settings.json`), it overrides everything else and IT has to change it; if it is in `~/.claude/settings.json`, edit it there.
3. `/health` and **Settings → Configuration** read "forwarding as sent to the gateway at ...". Calls appear with the Bedrock mark and the region-prefixed model id.

**Azure OpenAI**

1. Set `AZURE_OPENAI_ENDPOINT` to your resource URL and configure the upstream.
   ```bash
   agenticledger config set proxy.upstream_url "${AZURE_OPENAI_ENDPOINT:?Set AZURE_OPENAI_ENDPOINT first}"
   agenticledger stop && agenticledger start
   ```
2. Point the client's Azure endpoint at `http://localhost:8000`; keep
   your `api-key` header as it was.
3. Calls are tagged `azure-openai` and priced by the model the RESPONSE
   names, so deployment aliases can't hide the real model. Full guide:
   [docs/integrations/azure-openai.md](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/azure-openai.md).

**Local models (LM Studio, Ollama with the OpenAI API)**

1. Set the upstream to the local server:
   ```bash
   agenticledger config set proxy.upstream_url http://localhost:1234
   agenticledger stop && agenticledger start
   ```
2. `export OPENAI_BASE_URL=http://localhost:8000/v1` in the agent.
3. Models without configured prices show usage with unknown cost. See
   [docs/integrations/lm-studio.md](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/lm-studio.md).

**Gateways (OpenRouter, LiteLLM)**

1. Set the upstream to the gateway:
   ```bash
   agenticledger config set proxy.upstream_url https://openrouter.ai/api
   agenticledger stop && agenticledger start
   ```
2. `export OPENAI_BASE_URL=http://localhost:8000/v1`; keep the gateway
   key as it was.
3. Check pricing for gateway-prefixed model IDs and configure any missing rates. See [openrouter.md](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/openrouter.md),
   [litellm.md](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/litellm.md).

Framework-specific recipes (CrewAI, LangGraph, AutoGen, Vercel AI SDK,
pydantic-ai, and more) live in [docs/integrations/](https://github.com/ShekharBhardwaj/AgenticLedger/tree/main/docs/integrations/).

---

## Coding agents - Claude Code, Ralph loops & friends

Claude Code (and most coding agents) can be pointed at the proxy with a single
environment variable - no headers, no code changes:

```bash
agenticledger start
```

```bash
export ANTHROPIC_BASE_URL=http://localhost:8000
claude
```

No upstream config needed: calls route to the provider matching their
wire format.

Agentic Ledger fingerprints Claude Code traffic automatically: every call is
tagged `framework=claude-code`, and instead of one undifferentiated bucket,
each Claude Code session appears under its **real session UUID** (the same id
`claude --resume` shows), with prompt-cache reads/writes captured and priced
correctly - cache traffic is where most of a coding agent's real spend lives.

Want a loop filed under a name you chose? Put one word in front of the
command you already run:

```bash
agenticledger run nightly-digest -- python agent.py
```

Your command runs exactly as before; its LLM calls land on the run tile
named `nightly-digest`, and each launch counts as the next iteration, so
tomorrow's run joins the same tile. Nothing in your agent's code changes.
Add `--project acme` to file the run under a dashboard project as it starts.

Running an overnight loop (Ralph-style `while :; do cat PROMPT.md | claude -p; done`)?
The same command with loop flags re-executes your command each iteration,
attributes every call to the run (via the base URL, no headers needed), and
stops on a completion promise, a budget ceiling, or the iteration cap:

```bash
AGENTICLEDGER_UPSTREAM_URL=https://api.anthropic.com \
AGENTICLEDGER_COMPLETION_PROMISE="ALL TASKS COMPLETE" \
uv run python -m agenticledger.proxy
```

```bash
agenticledger run overnight --max-iterations 50 --budget 25 -- \
  claude -p "$(cat PROMPT.md)" --dangerously-skip-permissions
```

Both `agenticledger run overnight -- …` and
`agenticledger run --run-id overnight -- …` launch the command **once**.
To repeat a named run, set `--max-iterations` explicitly. Scripts that
previously relied on ten launches with `--run-id` should add
`--max-iterations 10`. Unnamed runs still default to ten and use the folder
and minute as their name.

Reusing a name continues its iteration count and recorded spending.
`--budget` checks the ledger before launch and between iterations. It stops
if the limit has been reached or spend cannot be verified. A command already
running can still spend money. Set a run ceiling in the dashboard to enforce
a limit between individual model calls. When the agent prints the completion
promise, the loop exits with a cost and token summary.

For projects with shared Claude settings the runner temporarily updates the
local base URL. One runner at a time can own that setting. If it crashes,
the next launch recovers the prior value and keeps unrelated changes.

Iterating on the prompt? Rerun and use **⇆ compare** in Runs to diff
the two runs - cost, iterations, calls, and flags side by side - so "did the
new prompt actually help" gets a number instead of a feeling.

The same recipe works for any client with a base-URL override (Codex CLI,
opencode, OpenClaw, LiteLLM-based stacks) - set the OpenAI/Anthropic base URL
to the proxy and traffic is captured; add `x-agenticledger-*` headers when you
want explicit attribution.

**OTel-native tools** (Gemini CLI, Codex `[otel]`, AutoGen/AG2, Pydantic AI,
Vercel AI SDK) don't need the proxy at all - point their OTLP exporter at the
ledger and GenAI spans are ingested directly:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:8000
```

Both OTLP/HTTP encodings are accepted: JSON always, protobuf when the
`[otel]` extra is installed (the Docker image includes it). gRPC exporters
should switch to HTTP: `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`.

**Framework guides** - one per integration in
[docs/integrations](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/README.md): Claude Code, Codex CLI,
opencode, OpenClaw, BMAD-METHOD, LangGraph/LangChain, CrewAI, OpenAI Agents
SDK, Gemini CLI, AutoGen/AG2, Pydantic AI, Vercel AI SDK, LiteLLM,
OpenRouter, and LM Studio (fully offline: local model, local ledger).

**Production deployment** - TLS termination, auth keys, redaction, image
signature/SBOM verification, enterprise mirrors, and scaling guidance in
[docs/deployment.md](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/deployment.md).

---

## The numbers

On an Apple M3 Max with one million synthetic calls, a 50-row session page
took 75 ms on SQLite and 59 ms on local PostgreSQL 16. A run page took
89 ms and 78 ms respectively. Both returned the full counts of 25,000
sessions and 12,500 runs. These are warm median API times on a local test
machine. Filtering and counting still depend on history size.

See the [reproducible benchmark](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/performance.md) for the dataset,
concurrent capture rates, memory use, index cost and before-and-after results.
See [cost accuracy](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/accuracy.md) to check pricing against your provider.

## What gets captured

Every LLM call is stored with:

| Field | What it contains |
|---|---|
| `action_id` | UUID assigned at interception time |
| `session_id` | Run grouping (from header) |
| `pricing_evidence` | Effective model, rate source, token quantities and recorded charge on new calls. See [pricing](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/pricing.md). |
| `reasoning_tokens`, `cache_write_1h_tokens` | Optional subsets of output and cache writes. Each is billed once. |
| `timestamp` | When the call was made |
| `model_id` | Model used |
| `provider` | Which provider handled the call, for example `openai`, `anthropic`, `azure-openai` or `bedrock` |
| `messages` | Full message history sent to the model |
| `system_prompt` | Extracted system prompt |
| `tools` | Tool definitions available to the model |
| `tool_calls` | Tools the model decided to call |
| `tool_results` | What the tools returned (from next call's messages) |
| `content` | Model's text output |
| `stop_reason` | Why the model stopped |
| `tokens_in` / `tokens_out` | Token usage |
| `cache_read_tokens` / `cache_write_tokens` | Prompt-cache usage - reads and writes are priced correctly per provider |
| `thinking` | Extended-thinking output (Anthropic), captured separately from `content` |
| `cost_usd` | Cost from the provider's reported token usage and the price table. Empty when the model has no price or no usage was reported |
| `budget_estimate_usd` | The ledger's own estimate for a call that reported no usage, stored only while a budget or run ceiling applies |
| `latency_ms` | End-to-end response time |
| `status_code` | HTTP status from upstream - errors are captured too |
| `error_detail` | Upstream error message for non-200 responses |
| `agent_name` | From `x-agenticledger-agent-name`, else auto-detected (e.g. `claude-code`), else OpenRouter's `X-Title`, else `unnamed-<fingerprint>` of the agent's own instructions so headerless agents are still told apart |
| `framework` | From `x-agenticledger-framework` header, or fingerprint-detected (e.g. `claude-code`, `gemini-cli`, `litellm`) |
| `user_id` | From `x-agenticledger-user-id` header |
| `app_id` | From `x-agenticledger-app-id` header |
| `environment` | From `x-agenticledger-environment` header |
| `parent_action_id` | Parent call in a nested agent graph |
| `handoff_from` / `handoff_to` | Agent handoff tracking for the Flow DAG |

Calls through the [tool gateway](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md#the-record-of-each-tool-call) get a record of their own: who called (from the verified credential), which server and tool, what decided, the arguments, the result, how it ended and why. They follow the same capture and redaction settings as model calls and appear as steps on the trace's **Timeline**.

Beside the model calls, a session can carry the agent's own record: `agenticledger connect claude-code --hooks` installs Claude Code hooks that post what the agent did on its machine (tools run with input, output and duration, permissions asked or denied, sub-agents, compaction, session start and end) to `/v1/hooks/claude-code`. They become steps on the trace's **Timeline**, work behind a managed gateway, and are never used to steer the agent.

---

## API reference

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Liveness - `{"status":"ok","version":"..."}`. No auth, never touches the database. |
| `GET` | `/readyz` | Readiness checks the database. Standbys and unavailable replicas return `503`. Active replicas report `capture_dropped` and `gateway_record_failures`. |
| `GET` | `/metrics` | Prometheus metrics (captures persisted/dropped, queue depth). |
| `GET` | `/api/audit` | Audit trail of sensitive actions, newest first, hash-chained; filter by `action`, `actor`, `target`, `since`, `until`, page with `before_seq` (admin). |
| `GET` | `/api/audit/verify` | Walk the audit hash chain and name the first break, if any (admin). |
| `DELETE` | `/api/users/{user_id}` | Delete a user's captured calls, the tool executions linked to those calls, and the tool gateway records labelled with that user. Requires an admin with access to all projects. |
| `GET` | `/` | Live dashboard |
| `WS` | `/ws` | WebSocket stream - powers live dashboard updates |
| `GET` | `/api/sessions` | Sessions with aggregated stats, newest first. Page with `limit` (1 to 500, default 50) and `cursor` or `offset`. Filter with `project` (a name, `__starred__`, or `run:<id>`), `run_id`, `model`, `since`, `until` (ISO, on the last call) and `q` (id, label or agent). Read `X-Total-Count` and pass `X-Next-Cursor` back as `cursor` for the next page. `X-Next-Offset` is also available. |
| `GET` | `/api/runs` | Loop runs (explicit or auto-inferred) with iterations, cost, status, and flagged-call counts, newest first. Same paging and headers. Filters include `project`, `status` (`running`, `flagged`, `complete`, `ended`, `stopped`), `model`, `since`, `until`, `q` (id or label). |
| `GET` | `/api/runs/{run_id}` | One run's status (`running` / `flagged` / `complete` / `ended` / `stopped`) - poll this from loop scripts |
| `POST` | `/api/stop` | Stop all calls: the fleet-wide emergency stop. The proxy refuses every POST it would pass on until lifted, recorded model calls and anything else, including replays. Only POST is stopped; `count_tokens` stays open. An in-flight replay may finish. All remaining steps are cancelled, even if the stop is lifted immediately. The stop survives a restart (editor). `DELETE` lifts it, `GET` reports who engaged it and since when. |
| `GET` | `/api/sessions/{session_id}/tools` | Derived tool executions - each tool call paired with its result, latency, and error status |
| `GET` | `/api/sessions/{session_id}/gateway-calls` | What the tool gateway recorded for a session: who called which tool, what went in, what came back and how it ended |
| `GET` | `/api/gateway-calls?q=...` | Newest tool gateway records whose tool, server, agent, arguments or result contain the text. `limit` from 1 to 500, default 50 |
| `GET` | `/api/sessions/{session_id}/loop-block` | Whether the loop circuit breaker is holding a session, and why. `DELETE` lifts it without a restart and re-arms the guards from now (editor). |
| `DELETE` | `/api/sessions/{session_id}` | Delete a session and all its calls |
| `GET` | `/api/reports?days=30` | Spend insights: daily trend, model mix with signed cache savings, latency percentiles, per-agent and per-team totals |
| `GET` | `/api/whatif?model=...&run_id=...` | Reprice a run/session/call's captured tokens on another model - pure math, zero API calls |
| `POST` | `/api/tokens` | Mint scoped API tokens - including `role: ingest` team cards with `budget_daily` and their own `allow_models` / `deny_models` / `allow_providers` / `deny_providers` lists |
| `GET` | `/api/calls/{action_id}` | One call by id - follow a replay's parent back to its original |
| `GET` | `/api/replay/targets` | Configured replay destinations (feeds the dashboard's dropdown) |
| `GET` | `/api/replay/models` | Models a replay target actually serves (`?provider=`) |
| `GET` | `/auth/status` | Whether sign-in is configured here, the provider's name, and where it starts. No auth. |
| `GET` | `/auth/login` | Start the identity-provider sign-in (`?next=/app#/runs` to return somewhere specific) |
| `POST` | `/auth/logout` | End this sign-in and clear the cookie |
| `GET` | `/api/people` | Everyone who has signed in, with the role their groups grant and live sign-in count (admin) |
| `POST` | `/api/people/{id}/signout` | End every sign-in of one person, now (admin) |
| `POST` | `/api/people/{id}/remove` | A person leaves: their sign-ins and every key they own end at once, and they cannot sign in again until `/restore` (admin) |
| `GET` `POST` `DELETE` | `/api/invites` | Invites: list, make (`role`, `who`, `projects`, `days`) and end. The link is shown once (admin) |
| `POST` | `/api/people/{id}/access` | Change the role and projects of someone who was invited (admin) |
| `POST` | `/api/people/{id}/link` | A new sign-in link for someone who joined by link (admin) |
| `GET` `POST` `DELETE` | `/api/me/keys` | A signed-in person's own keys, when `AGENTICLEDGER_PERSONAL_KEYS` is on |
| `POST` | `/api/ws/ticket` | A one-minute, single-use ticket for the live `/ws` socket, minted with a key sent in a header (viewer) |
| `GET` | `/api/whoami` | What is the key I'm holding? Name, role, and team (for team cards) - the dashboard's ⚿ panel uses this |
| `GET` | `/api/replay/preview` | Check eligible inputs, destination and estimated cost before running a comparison |
| `POST` | `/api/replay/batch` | Replay a run, session or [pinned dataset version](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/evaluation-datasets.md#replay-a-dataset) on another model |
| `GET` | `/api/replay/jobs/{job_id}/reviews?action_id=ID` | [Review a verified answer](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/answer-reviews.md#api), costs and human agreement |
| `POST` | `/api/replay/jobs/{job_id}/reviews/{operation}` | Record a human decision or preview and confirm an optional model request |
| `GET` | `/api/replay/opportunities` | [Rank trial candidates](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/cost-optimization.md) on the latest visible dataset versions without making model calls |
| `POST` | `/api/replay/regression` | [Check a release](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/regression-testing.md#http-api) against pinned expectations and a previous result |
| `POST` | `/api/replay/compare/preview` | Review destinations, requests and combined cost for two to four models |
| `POST` | `/api/replay/compare` | Start a [reviewed comparison](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/evaluation-datasets.md#compare-multiple-models) with one job per model |
| `POST` | `/api/replay/compare/results` | Compare selected jobs from one dataset version without calling providers |
| `POST` | `/api/replay/jobs/{job_id}/cancel` | Cancel unsent requests in a dataset replay |
| `POST` | `/api/replay/jobs/{job_id}/evaluate` | Check retained response pairs against expected outcomes and compare quality, tool choices and cost. [Example](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/replay-evaluation.md) |
| `GET` | `/api/replay/jobs/{job_id}` | Batch progress and report card. Each new batch keeps a distinct job ID across restarts, including retries and cancelled steps. |
| `PUT` | `/api/labels/{scope}/{ref_id}` | Name, pin, or file a session/run under a project; mark it with an `icon` and a `color` from the picker's fixed lists (`""` clears either) |
| `GET` | `/api/projects` | Project names in use |
| `GET` | `/api/governance` | Active policies, shared daily totals and approvals for fleet administrators |
| `POST` | `/api/governance/approvals/{id}` | Approve one retry or reject with a reason |
| `GET` | `/api/governance/report` | Audit event counts by role and action over 1–90 days |
| `GET` | `/api/gateway` | Active version, model rules, fleet policy, attempts and worker cache statistics for fleet administrators |
| `POST` | `/api/gateway/preview` | [Validate a draft or restoration](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/intelligent-gateway.md#routing-api) without dispatching model requests |
| `POST` | `/api/gateway/publish` | Publish an audited routing revision to the active proxy |
| `GET` | `/api/gateway/history` | Read the 50 most recent routing revisions |
| `DELETE` | `/api/gateway/cache` | Clear this worker's semantic cache as a fleet administrator |
| `GET` | `/api/settings` | What the proxy is running with (admin; secrets masked), each row with the config key that sets it and its choices |
| `GET` / `PUT` | `/api/config` | The config file in effect and its values (secrets masked); `PUT {key, value}` writes one key (`null` clears), audited, applied on restart (admin) |
| `POST` | `/api/restart` | Restart the ledger in place so the config file is read again (admin) |
| `GET` | `/api/runs/{run_id}/cache-audit` | The repeat-discount this run was eligible for and received: verdict, reason, fix, exact discount, labeled estimate |
| `POST` | `/api/redetect` | Re-run framework detection over unattributed history; returns examined, updated, and per-framework counts |
| `POST` | `/api/replay` | Re-execute a captured call - same provider or translated to the other one (`model` + optional `provider`); result stored linked to the original |
| `GET` | `/api/search?q=...` | Search captured calls. Optional `agent`, `model`, `project`, `run`, `trace` and `session` filters match case-insensitive substrings. All filters apply before the `limit` (1 to 500, default 50). |
| `GET` | `/session/{session_id}` | All calls in a session, ordered by time |
| `GET` | `/explain/{action_id}` | Single call by action ID |
| `GET` | `/export/{session_id}` | JSON compliance export with SHA-256 integrity hash |
| `GET` | `/export/{session_id}/report` | Printable HTML audit report |
| `GET` | `/api/agents` | Fleet administrator view of agent permissions and active credential IDs |
| `POST` | `/api/agents/{id}/preview` | Check a tool or handoff permission without dispatching |
| `POST` | `/api/agents/check` | The same check for any caller, with its roles, attributes, sample arguments and, for a caller from an identity service, its `issuer`. Names the rule that decided |
| `POST` | `/api/agents/{id}/credentials` | Issue an expiring agent credential as a fleet administrator, with optional roles and attributes |
| `DELETE` | `/api/agents/sessions/{ref}` | Close one open session with a tool server as a fleet administrator |
| `DELETE` | `/agents/mcp/{server}` | An agent closes its own kept session, for a server with `sessions = true` |
| `GET` | `/agents/me` | Authenticated agent identity, who vouched for it, its roles, attributes and grants |
| `POST` | `/agents/mcp` | The same for every tool server at one address |
| `POST` | `/agents/mcp/{server}` | Discover or invoke authorized MCP tools |
| `GET` | `/api/guardrails` | What the guardrails do and what they found |
| `POST` | `/agents/handoff/{recipient}` | Deliver a message to an authorized agent inbox |
| `POST` | `/mcp` | MCP tool server - `list_sessions`, `explain`, `get_session`, `get_tool_calls`, `search`, `list_runs`, `get_run_status` |
| `POST` | `/v1/traces` | OTLP/HTTP JSON ingest - GenAI spans from OTel-native tools become ledger calls (`/v1/logs` also ingests Claude Code tool events into tool timings; `/v1/metrics` acked) |

**Examples:**
```bash
# All calls in a session
curl http://localhost:8000/session/run-1

# Search across all sessions
curl "http://localhost:8000/api/search?q=failed+to+connect"

# Download JSON audit trail (includes an integrity tag; keyed HMAC when configured)
curl http://localhost:8000/export/run-1 -o audit-run-1.json

# Printable HTML report - open in browser, print to PDF
open http://localhost:8000/export/run-1/report
```

---

## MCP server

For agents that need to **execute external tools**, configure the [agent gateway](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md) and use a dedicated agent token at `/agents/mcp/{server}`. Tool execution is opt-in. Rules in a policy file need `pip install 'agentic-ledger[policy]'`. The Docker image includes it.

Agentic Ledger exposes its captured data as an MCP (Model Context Protocol) tool server at `POST /mcp`. Point Claude Desktop, Cursor, or any MCP-compatible client at it to query traces directly from your AI assistant.

**Tools available:**

| Tool | Description |
|---|---|
| `list_sessions` | List recent sessions with cost, token, and call count summaries |
| `explain(action_id)` | Full trace for a single LLM call - prompt, tool calls, output, tokens, cost |
| `get_session(session_id)` | All calls in a session in chronological order |
| `search(query)` | Full-text search across all captured calls |
| `get_tool_calls(session_id or query)` | What agents sent through the tool gateway and what came back, by session or by search text |
| `list_runs` | Loop runs with iterations, cost, and status |
| `get_run_status(run_id)` | One run's status - lets an agent inspect its own loop and decide whether to continue |

**Configure in `claude_desktop_config.json`** (HTTP, against a running proxy):
```json
{
  "mcpServers": {
    "agenticledger": {
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

**Or as a stdio subprocess** - for clients that launch servers as commands
(no running proxy required). It opens the database the proxy uses:
`AGENTICLEDGER_DSN` if set, else the `db` in your config file, else
`~/.agenticledger/agenticledger.db`. Add `"--name", "demo"` to the args for a
named instance.
```json
{
  "mcpServers": {
    "agenticledger": {
      "command": "agenticledger",
      "args": ["mcp"]
    }
  }
}
```
If you start the proxy with `AGENTICLEDGER_DSN` or `AGENTICLEDGER_CONFIG` set
only in its shell, give the MCP entry the same variable in an `"env"` block,
with an absolute path.

If `AGENTICLEDGER_API_KEY` is set, pass it as a header:
```json
{
  "mcpServers": {
    "agenticledger": {
      "url": "http://localhost:8000/mcp",
      "headers": { "x-agenticledger-api-key": "your-key" }
    }
  }
}
```

Once connected, you can ask your assistant things like:
- *"What did the SearchAgent do in the last session?"*
- *"Show me all calls that mentioned rate limit errors"*
- *"What was the total cost of session run-abc123?"*

---

## Configuration reference

Every variable below can also live in `agenticledger.toml` - see
[Configuration](#configuration) for the file, the search order, and the
env-always-wins rule.

### Environment variables

**Core:**

| Variable | Required | Default | Description |
|---|---|---|---|
| `AGENTICLEDGER_TELEMETRY_CALLS` | No | _(off)_ | Record Claude Code's own `api_request` telemetry (sent to `/v1/logs`) as calls: model, tokens, cache, cost, latency, no prompt. For machines where a managed setting keeps the proxy out of the request path; see the [Claude Code guide](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/claude-code.md). Leave off when the proxy is in the path. |
| `AGENTICLEDGER_BEDROCK_GATEWAY_URL` | No | _(none)_ | Your company's Bedrock gateway. Bedrock-shaped calls are forwarded there exactly as the agent sent them, headers included; the ledger signs nothing and needs no AWS credentials. |
| `AGENTICLEDGER_TENANT` | No | Unset | [Tenant cluster](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/tenant-clusters.md) slug. Requires dedicated PostgreSQL storage and separate API, ingest and audit HMAC keys. |
| `AGENTICLEDGER_GUARDRAILS` | No | Off | [Guardrails](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/guardrails.md) as JSON. Overrides the guardrails table in TOML. |
| `AGENTICLEDGER_GUARDRAIL_KEY` | No | Random at each start | Keeps the stand-ins for masked secrets the same across restarts and replicas. |
| `AGENTICLEDGER_AGENTS` | No | Off | [Agent identities, tool servers and handoff permissions](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/agent-governance.md) as JSON. Overrides the agents table in TOML. |
| `AGENTICLEDGER_GOVERNANCE` | No | Off | [Shared budgets and approval rules](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/enterprise-governance.md) as JSON. Overrides the governance table in TOML. |
| `AGENTICLEDGER_GATEWAY` | No | Off | [Routing and cache rules](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/intelligent-gateway.md) as JSON. Overrides the gateway table in TOML. |
| `AGENTICLEDGER_UPSTREAM_URL` | No | Automatic | Omit for direct OpenAI and Anthropic routing. Set an explicit provider or gateway root to pin requests to that server. Azure OpenAI requires a resource URL. Bedrock uses separate settings. |
| `AGENTICLEDGER_UPSTREAM_TIMEOUT` | No | `600` | Seconds the ledger waits while a model server sends nothing. A call that keeps sending data is never cut, however long it runs. A call that stays silent longer than this fails with HTTP 502, and its record names this setting. A streamed call that goes silent partway is cut, and its record says the same. Raise it for models that think for a long time before answering, most of all on calls that are not streamed. From 1 to 86400. Connecting to the server is limited to 120 seconds, or to this setting when it is lower. Managed gateway routes keep their own limit of 60 seconds a call. Also `[proxy] upstream_timeout`, and in Settings. |
| `AGENTICLEDGER_TLS` | No | _(off)_ | `1` adds a dashboard-only https listener with a self-generated certificate (the phone warns once). The agent port stays plain http. |
| `AGENTICLEDGER_TLS_PORT` | No | `8443` | Port for the https dashboard listener. |
| `AGENTICLEDGER_DSN` | No | SQLite | Defaults to `~/.agenticledger/agenticledger.db` for native commands or `/data/agenticledger.db` in Docker. Accepts a SQLite DSN or Postgres URI. |
| `AGENTICLEDGER_HOST` | No | `127.0.0.1` | A native ledger listens on this machine only. Earlier versions listened on every interface. Set `0.0.0.0` (or `agenticledger config set proxy.host 0.0.0.0`) to let other machines connect. Docker listens on all container interfaces, so publish to host loopback. |
| `AGENTICLEDGER_PORT` | No | `8000` | Port to run on. |
| `AGENTICLEDGER_API_KEY` | No | _(none)_ | Master admin key. When set, the dashboard, read, and management endpoints require authentication; the key grants the `admin` role and bootstraps API tokens (below). Skip for local dev; set when the proxy is on a server - you choose the value. |
| `AGENTICLEDGER_OIDC_ISSUER` / `_CLIENT_ID` / `_CLIENT_SECRET` | No | _(none)_ | Sign in with an identity provider (OpenID Connect, code flow with PKCE). `_ROLE_MAP` (`group=role,...`) decides roles; unmapped people are refused. `_GROUPS_CLAIM` (`groups`), `_SCOPES`, `_PROVIDER_NAME` optional. The redirect uses `AGENTICLEDGER_PUBLIC_URL`. |
| `AGENTICLEDGER_OIDC_SCOPE_MAP` | No | _(none)_ | `group=project,...` (a group may repeat): people in a mapped group see only those projects, everywhere the ledger reads; unfiled work is invisible to them. People in no mapped group are unscoped. |
| `AGENTICLEDGER_GOOGLE_CLIENT_ID` / `_CLIENT_SECRET`, `AGENTICLEDGER_GITHUB_CLIENT_ID` / `_CLIENT_SECRET` | No | _(none)_ | People sign in with their own Google or GitHub account. An invite decides what each may do. |
| `AGENTICLEDGER_INVITES` | No | on without an identity provider | Whether an administrator can invite people with a link that works once. |
| `AGENTICLEDGER_MEMBERS_SEE` | No | `all` | `own` limits each signed-in person who is not an administrator to work done with their own keys, plus the projects their groups grant. See [Seeing only your own work](#seeing-only-your-own-work). |
| `AGENTICLEDGER_PERSONAL_KEYS` | No | _(off)_ | `on` lets each signed-in person make keys for their own agents, for up to 90 days. A key opens the relay and reads nothing. |
| `AGENTICLEDGER_SESSION_IDLE_HOURS` / `_MAX_HOURS` | No | `12` / `168` | How long a sign-in lives: idle limit, and the absolute limit. |
| `AGENTICLEDGER_INGEST_KEY` | No | _(none)_ | When set, the proxy forwards a request only if it carries a matching `x-agenticledger-ingest-key` header - closing the open relay. Off by default, so set a key before other machines can reach the ledger. One case needs a key even when this is unset: a Bedrock call the ledger signs with its own AWS credentials, from a caller that is not on the ledger's own machine, needs an ingest key or team card. |
| `AGENTICLEDGER_REPLAY_API_KEY` | No | _(none)_ | Key for same-provider replay through the proxy's own upstream - the proxy never stores agent credentials, so re-execution needs its own. |
| `AGENTICLEDGER_REPLAY_OPENAI_KEY` / `_URL` | No | _(none)_ / provider API | Cross-provider replay target: replay **any** capture on OpenAI-format models. Point `_URL` at LM Studio (`http://localhost:1234`, any key) and replaying your captured Claude calls on a local model is **free**. |
| `AGENTICLEDGER_REPLAY_ANTHROPIC_KEY` / `_URL` | No | _(none)_ / provider API | Cross-provider replay target for Claude models. |
| `AGENTICLEDGER_*_KEY_FILE` | No | _(none)_ | Every key above also reads from a file named by its `_FILE` variant - the Docker-secrets pattern; keeps keys out of shell history. |
| `AGENTICLEDGER_EXPORT_HMAC_KEY` | No | _(none)_ | When set, compliance exports carry a tamper-evident keyed `hmac-sha256` integrity tag instead of a plain `sha256` checksum. |
| `AGENTICLEDGER_EXTRA_PATHS` | No | _(none)_ | Comma-separated additional request paths to capture, e.g. `v1/responses,v1/custom`. Built-in paths (`v1/chat/completions`, `v1/completions`, `v1/messages`, `v1/responses`) are always captured and held to limits and stop, and to budgets when the model has a price. `v1/messages/count_tokens` is always captured too, as a free call: limits, lists, budgets and stop do not apply to it. So are the other addresses gateways serve them at: without `v1/`, with a trailing slash, under `openai/` or `anthropic/`, and as `engines/<model>/...`. |
| `AGENTICLEDGER_ASYNC_CAPTURE` | No | `off` | Persist captures on a background worker so storage never adds latency to the agent's call. Trade-off: reads become **eventually consistent** (a just-captured call may not be queryable for a brief moment). Recommended for high throughput. |
| `AGENTICLEDGER_CAPTURE_QUEUE_MAX` | No | `10000` | Max captures buffered in async mode before load is shed (drops are counted in `/metrics`). |
| `AGENTICLEDGER_STREAM_USAGE` | No | `on` | A streamed chat completion reports token counts only when asked. `on`: when the client does not say either way, the ledger asks (`stream_options.include_usage`) and keeps the extra usage event out of the client's stream. If a server refuses the option, the call fails with the server's own answer. When that answer names the option, the call's record says so: set `off`, which applies to every server the ledger talks to. If a server reports no counts for streamed calls, tokens and cost stay empty for those calls. `keep`: ask, and relay the usage event too. `off`: send every request exactly as written. |
| `AGENTICLEDGER_CAPTURE_LEVEL` | No | `full` | `full` stores everything; `metadata` stores only metrics/metadata (model, tokens, cost, latency, agent, status) and drops prompts, responses, and tools. |
| `AGENTICLEDGER_REDACT` | No | _(off)_ | Redact PII/secrets in stored data: `all`, or a comma list of `email,ssn,credit_card,ip,api_key`. Replaces matches with `[REDACTED:<label>]`. Only the stored copy is affected - the agent's response is untouched. |
| `AGENTICLEDGER_REDACT_PATTERNS` | No | _(none)_ | Extra redaction regexes as JSON: `{"label": "regex", ...}` or `["regex", ...]`. |
| `AGENTICLEDGER_RETENTION_DAYS` | No | _(keep forever)_ | Delete captured calls older than N days via a background purge worker. |
| `AGENTICLEDGER_AUDIT_LOG` | No | `on` | Record an audit trail of who viewed/exported/deleted what plus token/erasure actions, failed logins, rejected ingest credentials and MCP reads. Set `0` to disable. |
| `AGENTICLEDGER_AUDIT_STRICT` | No | `off` | Refuse (HTTP 503) any audited action the log cannot record. Off, the failed write is counted (`agenticledger_audit_dropped_total`) and logged, and the action proceeds. |
| `AGENTICLEDGER_AUDIT_HMAC_KEY` | No | _(none)_ | Key the audit hash chain with HMAC-SHA256. Without it the chain is plain SHA-256: it catches edits, but a writer with database access can re-chain. `_FILE` variant accepted. |
| `AGENTICLEDGER_AUDIT_STDOUT` | No | `off` | Also print each audit row as one JSON line on stdout, for log scrapers and SIEM agents. With OTel export configured, rows are also sent as OTLP log records. |

**Cost budgets** - block calls that exceed a spend limit (returns HTTP 429):

| Variable | Default | Description |
|---|---|---|
| `AGENTICLEDGER_BUDGET_SESSION` | _(none)_ | Max USD per `session_id` across its lifetime. |
| `AGENTICLEDGER_BUDGET_AGENT` | _(none)_ | Max USD per `agent_name` per calendar day (UTC). |
| `AGENTICLEDGER_BUDGET_DAILY` | _(none)_ | Max USD total across all calls per calendar day (UTC). |
| `AGENTICLEDGER_BUDGET_USER` | _(none)_ | Max USD per `user_id` per calendar day (UTC) - follows the user across sessions. |
| `AGENTICLEDGER_BUDGET_STATUS` | `429` | HTTP status for budget blocks. `429` ships with an honest `Retry-After` (seconds until the UTC-midnight window reset); set `402` if your clients retry 429s aggressively - nothing retries Payment Required. |
| `AGENTICLEDGER_BUDGET_ACTION` | `block` | What happens when a budget is exceeded: `block` returns HTTP 429 (call never reaches the LLM), `warn` lets the call through and fires a webhook alert, `both` blocks and fires the webhook. |
| `AGENTICLEDGER_BUDGET_UNPRICED` | `allow` | A model with no price in the packs cannot be counted. `allow` records it with cost unknown (never $0), lets it through uncounted, and names it in the log; `refuse` turns it away while any budget applies. |

Budgets and run ceilings hold under concurrency. Each admitted call holds a reservation (its text at four chars per token plus its `max_tokens`, priced like any call) until its real cost is recorded, so a burst of parallel calls cannot each pass the same remaining room. The single call that crosses the line still goes through, as one caller always did, so overshoot is bounded to one call's cost. A reservation is released the moment the call is recorded, fails, is dropped, or is refused. An image, audio clip or file sent as base64 inside the request counts as 1,000 tokens.

When a successful call reports no token usage, its recorded cost stays unknown. While a budget or run ceiling applies, the ledger stores an estimate instead (the request plus the text that came back, never more than the reservation) and counts it. Spend totals are recorded cost plus these estimates, the estimated part is reported as `estimated_cost_usd`, and the dashboard marks such a total "includes estimate". See [when no usage comes back](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/pricing.md#when-no-usage-comes-back).

**Allow and deny lists** - refuse a model or provider before any quota is spent (returns HTTP 403 with the rule named, so agents stop rather than retry). Patterns are shell globs, matched case-insensitively. Deny wins over allow; an allow list that exists admits only what it names. Team cards can carry the same four lists (see [Team cards](#team-cards---one-proxy-many-teams)); the fleet lists always apply and a card can only narrow them.

| Variable | Default | Description |
|---|---|---|
| `AGENTICLEDGER_ALLOW_MODELS` | _(none)_ | Comma-separated model patterns, e.g. `claude-*,gpt-4o`. When set, only matching models pass. |
| `AGENTICLEDGER_DENY_MODELS` | _(none)_ | Model patterns refused outright, e.g. `*-preview`. |
| `AGENTICLEDGER_ALLOW_PROVIDERS` | _(none)_ | Provider names or patterns (`openai`, `anthropic`, `bedrock`, `azure-openai`). When set, only these pass. |
| `AGENTICLEDGER_DENY_PROVIDERS` | _(none)_ | Providers refused outright. |

**Rate limits** - block calls that exceed request frequency (returns HTTP 429, sliding 60-second window). Every refused model call is recorded as an amber `blocked:` row with the reason, counted per session and team in Reports and in `/metrics` (`agenticledger_refusals_total{reason=...}`), so a retry storm is visible instead of vanishing:

| Variable | Default | Description |
|---|---|---|
| `AGENTICLEDGER_RATE_LIMIT_RPM` | _(none)_ | Max requests per minute globally. |
| `AGENTICLEDGER_RATE_LIMIT_SESSION_RPM` | _(none)_ | Max requests per minute per `session_id`. |
| `AGENTICLEDGER_RATE_LIMIT_AGENT_RPM` | _(none)_ | Max requests per minute per `agent_name`. |
| `AGENTICLEDGER_RATE_LIMIT_USER_RPM` | _(none)_ | Max requests per minute per `user_id`. |

**Loop engine** - every call is stitched into ReAct threads (`thread_id`, `step_index`, `prev_action_id`) and fresh-context loop iterations are grouped into runs, with stuck-loop detection:

| Variable | Default | Description |
|---|---|---|
| `AGENTICLEDGER_LOOP_ACTION` | `warn` | `warn` records `loop_flags` and fires a `loop_flag` webhook alert; `block` additionally returns HTTP 429 (`loop_detected`) for a session that tripped a guard, records each refusal, and can be lifted without a restart from the session in the dashboard (`DELETE /api/sessions/{id}/loop-block`; the guards re-arm from that point); `off` disables inference. |
| `AGENTICLEDGER_LOOP_REPEAT_THRESHOLD` | `3` | Consecutive identical tool calls (same tool, same arguments) before a thread is flagged stuck. |
| `AGENTICLEDGER_LOOP_MAX_STEPS` | _(none)_ | Flag (and in block mode, stop) threads that exceed this many ReAct steps. |
| `AGENTICLEDGER_LOOP_RUN_GAP_SECONDS` | `900` | Max gap between fresh-context spawns (same system prompt) that still count as iterations of one run. |
| `AGENTICLEDGER_COMPLETION_PROMISE` | _(none)_ | Regex matched against response text. On match the call is flagged `completion_promise` and the run's status becomes `complete` - loop runners poll `GET /api/runs/{run_id}` and stop. |

**Alerts** - POST to your webhook when a threshold is breached (does not block calls - see [Alerts](#alerts)):

| Variable | Default | Description |
|---|---|---|
| `AGENTICLEDGER_ALERT_WEBHOOK_URL` | _(none)_ | URL to POST alert payloads to. Required for any alerts to fire. Slack, Discord and PagerDuty URLs get their native shape. |
| `AGENTICLEDGER_ALERT_FORMAT` | `auto` | Payload shape: `auto` reads the webhook host; `generic`, `slack`, `discord` or `pagerduty` forces one. |
| `AGENTICLEDGER_ALERT_PAGERDUTY_KEY` | _(none)_ | PagerDuty Events v2 integration key; needed when the webhook is `events.pagerduty.com`. `_FILE` variant accepted. |
| `AGENTICLEDGER_PUBLIC_URL` | _(none)_ | Where the dashboard is reachable (`https://ledger.example.com`), so notifications about a run or session link to it. |
| `AGENTICLEDGER_DIGEST_HOUR` | _(off)_ | UTC hour (0-23) to POST a daily spend digest - last 24h totals, cache savings, top models/agents - to the alert webhook. Slack-incoming-webhook friendly (`text`). |
| `AGENTICLEDGER_ALERT_COST_PER_CALL` | _(none)_ | Alert when a single call costs more than `$X`. |
| `AGENTICLEDGER_ALERT_LATENCY_MS` | _(none)_ | Alert when a single call takes longer than `Xms`. |
| `AGENTICLEDGER_ALERT_ERROR_RATE` | _(none)_ | Alert when session error rate exceeds `X` (e.g. `0.5` = 50%). |
| `AGENTICLEDGER_ALERT_DAILY_SPEND` | _(none)_ | Alert when daily spend crosses `$X`. Unlike budgets, this does not block calls. |

**OpenTelemetry** - emit spans to any OTLP-compatible collector (requires `pip install "agentic-ledger[otel]"` - see [OpenTelemetry export](#opentelemetry-export)):

| Variable | Default | Description |
|---|---|---|
| `AGENTICLEDGER_OTEL_ENDPOINT` | _(none)_ | OTLP/HTTP base URL, e.g. `http://localhost:4318`. OTel export is disabled when not set. |
| `AGENTICLEDGER_OTEL_SERVICE_NAME` | `agenticledger` | Value of `service.name` reported to the collector. |
| `AGENTICLEDGER_OTEL_HEADERS` | _(none)_ | Comma-separated `key=value` auth headers, e.g. `x-honeycomb-team=abc123`. |

**Pricing overrides** - override or extend the built-in per-token pricing table (merged at startup):

| Variable | Default | Description |
|---|---|---|
| `agenticledger pricing update` | | Fetch the current price packs from the repository into `~/.agenticledger/pricing/` (overrides built-ins on next start). Network is touched only when you run it (the same is true of `agenticledger upgrade`); nothing phones home on its own. |
| `AGENTICLEDGER_PRICING` | _(none)_ | Inline JSON map of model → `[input_per_million, output_per_million]` USD. E.g. `'{"gpt-4o": [2.50, 10.00], "my-model": [1.00, 2.00]}'`. |
| `AGENTICLEDGER_PRICING_FILE` | _(none)_ | Path to a JSON file with the same format. Applied after `AGENTICLEDGER_PRICING`. |

A model takes a listed price only when its name is the listed name plus a gateway prefix in front (`openai/`, `us.anthropic.`) or a dated snapshot, version stamp or `latest` behind. Any other ending, such as a new tier or a deployment suffix like `gpt-4o-prod`, is recorded as unpriced rather than given the shorter name's price. Add a rate for it here. Your own entries also cover a tag after a colon (`llama3.2` prices `llama3.2:3b`). See [how matching works](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/pricing.md#how-matching-works).

---

### Common startup examples

Run one of these foreground commands. For the Postgres example, install
the `[postgres]` extra and set the database URL and keys first.

```bash
# Local development with automatic OpenAI and Anthropic routing
agenticledger serve

# LiteLLM gateway
AGENTICLEDGER_UPSTREAM_URL=http://127.0.0.1:4000 agenticledger serve

# Postgres with dashboard and ingest keys, budgets and rate limits
AGENTICLEDGER_DSN="${DATABASE_URL:?Set DATABASE_URL first}" \
AGENTICLEDGER_API_KEY="${AGENTICLEDGER_API_KEY:?Set the dashboard key first}" \
AGENTICLEDGER_INGEST_KEY="${AGENTICLEDGER_INGEST_KEY:?Set the ingest key first}" \
AGENTICLEDGER_BUDGET_DAILY=20.00 \
AGENTICLEDGER_BUDGET_SESSION=2.00 \
AGENTICLEDGER_RATE_LIMIT_SESSION_RPM=20 \
AGENTICLEDGER_RATE_LIMIT_USER_RPM=60 \
agenticledger serve
```

For a protected endpoint, include the dashboard key header in the request.
```bash
curl -H "x-agenticledger-api-key: $AGENTICLEDGER_API_KEY" http://127.0.0.1:8000/session/hello-openai
```

With no `AGENTICLEDGER_API_KEY` set, the dashboard and its APIs are open only to a caller on the ledger's own machine that reaches it as `localhost` or `127.0.0.1` (a name ending in `.localhost`, any `127.x` address and `[::1]` also count). Every other caller needs the pairing key, including the same machine under another name and visitors that arrive through a reverse proxy that sends `X-Forwarded-For`. A reverse proxy that does not send it can let a visitor pass as local, so set `AGENTICLEDGER_API_KEY` behind any proxy. A web page on another site is refused. See [who counts as the local machine](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/deployment.md#who-counts-as-the-local-machine) and the [reverse proxy](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/deployment.md#reverse-proxy) notes.

Keys travel in headers only. A key in a query string (`?api_key=`, `?token=`) is refused with a 401 that says why: URLs end up in access logs, proxy logs, browser history and Referer headers. In a browser, paste the key into the dashboard's ⚿ panel, or open the pairing link from `agenticledger share`, which carries the key after the `#` (the URL fragment, which a browser never sends to any server).

#### Sign in with your identity provider (OpenID Connect)

For people, not scripts: point the ledger at your identity provider and the ⚿ panel gains a **Sign in with Okta** button (or whatever you name it). The code flow with PKCE, ID tokens verified against the provider's keys (RS256), and your groups decide the role: a person whose groups map to nothing is refused, told why, and recorded. Keys keep working beside it for agents and scripts.

```bash
AGENTICLEDGER_OIDC_ISSUER=https://your-org.okta.com
AGENTICLEDGER_OIDC_CLIENT_ID=0oa...
AGENTICLEDGER_OIDC_CLIENT_SECRET_FILE=/run/secrets/oidc   # omit for a public client
AGENTICLEDGER_OIDC_ROLE_MAP=ledger-admins=admin,ledger-editors=editor,ledger-viewers=viewer
AGENTICLEDGER_PUBLIC_URL=https://ledger.example.com          # the redirect back lands here
```

Register `https://ledger.example.com/auth/callback` as the redirect URI with the provider. A sign-in is a server-side row the browser holds a cookie for (httponly, SameSite=Lax, Secure over https): it ends after 12 idle hours or 7 days (`AGENTICLEDGER_SESSION_IDLE_HOURS`, `AGENTICLEDGER_SESSION_MAX_HOURS`), on Sign out, or when an admin ends it (`POST /api/people/{id}/signout`). Mutating requests that ride a cookie must come from the dashboard's own origin. Every audit row names the person by email. `GET /api/people` lists who has signed in, with their role and groups.

##### Without a company sign-in: invites, Google and GitHub

Setting up for several people? Follow the [team guide](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/teams.md).

With `AGENTICLEDGER_API_KEY` set and no identity provider, an administrator opens **Settings → People and keys** and makes an invite. It is a link for one person, with a role and, if you want, a list of projects. It works once and runs out after 7 days. Set `AGENTICLEDGER_PUBLIC_URL` so the link leads to an address the person can reach, and serve it over https.

- **With the link alone.** The person opens it and is signed in on that browser, under the name you gave. That sign-in lasts 90 days, or until it is unused for 30 (your own session limits win if you set them). For another device, make a **New sign-in link**. Whoever opens the link first gets in, so send it privately.
- **With their own account.** Set up Google, GitHub or both, and an invite then needs one of those accounts with a verified email address. If you put an address on the invite, only that address can use it. Next time they sign in with the account, without a link.

```bash
AGENTICLEDGER_GITHUB_CLIENT_ID=...          # redirect address: https://ledger.example.com/auth/github/callback
AGENTICLEDGER_GITHUB_CLIENT_SECRET_FILE=/run/secrets/github
AGENTICLEDGER_GOOGLE_CLIENT_ID=...          # redirect address: https://ledger.example.com/auth/google/callback
AGENTICLEDGER_GOOGLE_CLIENT_SECRET_FILE=/run/secrets/google
```

An account without an invite is refused, and the page says which account was used and what to do next. No password is kept anywhere. **Change access** sets a new role or projects from the person's next request, and **Remove** ends everything. Where an identity provider is configured, invites are off unless you set `AGENTICLEDGER_INVITES=on`, so nobody gets in past your groups by accident.

**Scoped access.** `AGENTICLEDGER_OIDC_SCOPE_MAP=team-alpha=alpha,team-alpha=alpha-infra` makes anyone in `team-alpha` see exactly those projects: the lists, single sessions and runs, search, reports, exports, what-if, replay and the MCP tools all answer inside the scope, and anything outside it reads as not found. Work filed under no project is invisible to a scoped person until someone files it. A person in no mapped group is unscoped and sees everything their role allows, as before. Scoped editors can file work only under their own projects.

**Keys that belong to a person.** A key can carry its owner. Then every call made with it is recorded under that person, whatever `x-agenticledger-user-id` says. What the caller wrote is kept as `user_label`, and `person_id` marks the name as verified. A call without `person_id` has only the caller's word for its user. Give a person a team card with `person_id` in `POST /api/tokens`, or an agent credential with `person_id` in `POST /api/agents/{name}/credentials`. With `AGENTICLEDGER_PERSONAL_KEYS=on`, people also make their own with `POST /api/me/keys` (`{"name": "Laptop", "days": 30}`).

When someone leaves, `POST /api/people/{id}/remove` ends their sign-ins and every key they own in one step. The ledger does not hear from the identity provider that a person has left, so remove them here too. Their records stay.

##### Seeing only your own work

By default a signed-in person sees everything their role allows. With `AGENTICLEDGER_MEMBERS_SEE=own`, viewers and editors see only the work done with keys they own, plus the projects their groups grant. This holds for lists, search, single traces and runs, reports, exports, replay and the MCP tools. Anything else reads as not found. Administrators see everything, unless their groups are mapped to projects.

Before you switch it on:

- Work from before keys had owners belongs to nobody, so only administrators and project members see it. The same goes for calls made without a personal key.
- A trace or run that two people wrote in is hidden from both, unless it is filed under a project they can see.
- To share work, file it under a project the other person's groups grant.
- API tokens, the master key and the pairing key are not people. They still see everything their role allows, so give them out with care.

To try it without a provider: `agenticledger idp` runs a test provider on loopback with four fake people (alice is an admin, dave has no mapped group), prints the four lines to set, and says on every page that it is not for production.

#### Scoped API tokens (RBAC)

The master key is convenient but coarse. For team access, mint **scoped, revocable tokens** with roles instead of sharing the master secret. Tokens are random secrets shown once at creation; only their SHA-256 hash is stored.

Roles are hierarchical, with one exception: `ingest` sits outside the hierarchy and opens only the proxy path.

| Role | Can |
|---|---|
| `ingest` | send calls through the proxy only (this is what a team card is): attributes each call to its team and carries the team's daily budget; cannot read the dashboard, API, export or MCP |
| `viewer` | read captured data - dashboard, API, export, MCP |
| `editor` | viewer + delete sessions |
| `admin` | editor + manage API tokens |

```bash
# Mint a viewer token (admin only - use the master key to bootstrap)
curl -X POST http://localhost:8000/api/tokens \
  -H "x-agenticledger-api-key: my-secret" \
  -H "content-type: application/json" \
  -d '{"name": "grafana-readonly", "role": "viewer", "expires_in_days": 90}'
# → {"token_id": "...", "token": "agl_…", "role": "viewer", ...}  (token shown once)

# Use it (Authorization: Bearer or the x-agenticledger-token header)
curl -H "Authorization: Bearer agl_…" http://localhost:8000/api/sessions

# List and revoke
curl -H "x-agenticledger-api-key: my-secret" http://localhost:8000/api/tokens
curl -X DELETE -H "x-agenticledger-api-key: my-secret" http://localhost:8000/api/tokens/<token_id>
```

> Tokens and roles apply only when `AGENTICLEDGER_API_KEY` is set; the master key is the admin bootstrap for minting tokens. Without it, a caller on the ledger's own machine is let in and every other caller needs the pairing key. The live `/ws` feed accepts a header (`Authorization: Bearer` or `x-agenticledger-token`) or a ticket: a browser cannot put a header on a websocket handshake, so the dashboard first calls `POST /api/ws/ticket` with its key in a header and connects with `/ws?ticket=...`, a random one-minute, single-use ticket that is worthless once used. Unauthenticated connects, and any connect with a key in its URL, are rejected with close code 1008.

---

### Request headers

Pass these from your agent on each LLM call. All optional. They enrich captured data, power the Flow tab, and enable per-dimension budgets and rate limits.

| Header | Default | Description |
|---|---|---|
| `x-agenticledger-session-id` | _(none)_ | Groups all calls in a run. Use a consistent ID per agent execution (e.g. a UUID or `"run-1"`). Without this, calls are stored but not grouped in the dashboard. |
| `x-agenticledger-user-id` | _(none)_ | End user who triggered this run. Enables per-user rate limiting and auditing. |
| `x-agenticledger-agent-name` | _(none)_ | Name of the agent making this call (e.g. `"orchestrator"`, `"researcher"`). Powers the Flow tab DAG and agent-level budgets and rate limits. |
| `x-agenticledger-app-id` | _(none)_ | Application name or ID. Useful when multiple apps share one proxy. |
| `x-agenticledger-parent-action-id` | _(none)_ | The `action_id` of the call that spawned this one. When set, the Trace tab draws explicit parent→child connectors. Without it, the Trace tab infers relationships from timestamps automatically. |
| `x-agenticledger-environment` | `development` | `production`, `staging`, or `development`. Shown in the dashboard. |
| `x-agenticledger-handoff-from` | _(none)_ | Agent handing off control (e.g. `"orchestrator"`). Renders as a directed edge in the Flow DAG. |
| `x-agenticledger-handoff-to` | _(none)_ | Agent receiving control (e.g. `"researcher"`). Renders as a directed edge in the Flow DAG. |
| `x-agenticledger-framework` | _(auto-detected)_ | Framework/tool making the call (e.g. `"langgraph"`, `"bmad"`). When absent, well-known clients are fingerprinted automatically (Claude Code, Gemini CLI, LiteLLM). |
| `x-agenticledger-run-id` | _(auto-inferred)_ | Groups sessions into a loop run (e.g. a Ralph overnight run). When absent, fresh-context sessions sharing a system prompt within `AGENTICLEDGER_LOOP_RUN_GAP_SECONDS` are grouped automatically. |
| `x-agenticledger-iteration` | _(auto-inferred)_ | Iteration number within the run. |

**Single agent - fully annotated:**
```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="your-openai-key",
    default_headers={
        "x-agenticledger-session-id":  "run-abc123",
        "x-agenticledger-user-id":     "user-42",
        "x-agenticledger-agent-name":  "researcher",
        "x-agenticledger-app-id":      "my-app",
        "x-agenticledger-environment": "production",
    },
)
```

**Multi-agent system - tracking handoffs:**
```python
from openai import OpenAI

# Orchestrator
orchestrator_client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="your-openai-key",
    default_headers={
        "x-agenticledger-session-id":  "run-abc123",
        "x-agenticledger-agent-name":  "orchestrator",
    },
)

# Researcher (receives handoff from orchestrator)
researcher_client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="your-openai-key",
    default_headers={
        "x-agenticledger-session-id":   "run-abc123",
        "x-agenticledger-agent-name":   "researcher",
        "x-agenticledger-handoff-from": "orchestrator",
        "x-agenticledger-handoff-to":   "researcher",
    },
)
```

The Flow tab renders `orchestrator → researcher` as a DAG with cost and latency on each node.

**OpenAI Agents SDK (`openai-agents`) - per-agent clients:**

The `openai-agents` SDK uses its own internal OpenAI client. To pass Agentic Ledger headers you need to create a client per agent using `OpenAIResponsesModel` and set it as the agent's `model`.

```python
import uuid
import os
from openai import AsyncOpenAI
from agents import Agent
from agents.models.openai_responses import OpenAIResponsesModel

SESSION_ID = f"run-{uuid.uuid4().hex[:8]}"  # one per execution
BASE_URL = os.getenv("OPENAI_BASE_URL")      # e.g. http://localhost:8000/v1

def al_model(agent_name: str, model: str = "gpt-4o-mini",
             handoff_from: str | None = None, handoff_to: str | None = None):
    """Create a model instance that sends Agentic Ledger metadata headers."""
    if not BASE_URL:
        return model  # proxy not configured - use default client
    headers = {
        "x-agenticledger-session-id": SESSION_ID,
        "x-agenticledger-agent-name": agent_name,
    }
    if handoff_from:
        headers["x-agenticledger-handoff-from"] = handoff_from
    if handoff_to:
        headers["x-agenticledger-handoff-to"] = handoff_to
    client = AsyncOpenAI(base_url=BASE_URL, api_key=os.getenv("OPENAI_API_KEY", ""),
                         default_headers=headers)
    return OpenAIResponsesModel(model=model, openai_client=client)

planner = Agent(name="PlannerAgent", model=al_model("PlannerAgent", handoff_to="SearchAgent"), ...)
searcher = Agent(name="SearchAgent",  model=al_model("SearchAgent",  handoff_from="PlannerAgent", handoff_to="WriterAgent"), ...)
writer   = Agent(name="WriterAgent",  model=al_model("WriterAgent",  handoff_from="SearchAgent",  handoff_to="EmailAgent"), ...)
emailer  = Agent(name="EmailAgent",   model=al_model("EmailAgent",   handoff_from="WriterAgent"), ...)
```

Each agent's calls are tagged with its name and pipeline position. The Flow tab renders the full `PlannerAgent → SearchAgent → WriterAgent → EmailAgent` DAG automatically.

> **Why per-agent clients?** `set_default_openai_client()` sets a single global client - fine for single-agent apps, but it can't carry different `agent_name` or `handoff_*` headers per agent in a multi-agent system. Per-agent `OpenAIResponsesModel` instances are the correct approach.

---

## Alerts

Agentic Ledger posts to your webhook URL when a threshold is breached, a loop is flagged, a run hits a wall, or a run ends. Slack incoming webhooks, Discord webhooks and PagerDuty Events v2 are recognised from the URL and get their native shape (override with `AGENTICLEDGER_ALERT_FORMAT`); anything else gets the plain JSON below.

**Reliable by construction.** Every notification is tried three times with backoff (1s, 3s, 9s) off the request path, said once per window (a crossed daily spend threshold once a day, a crossed budget warning or a flagged loop once per ten minutes, a run hitting a wall once an hour), and recorded: **Settings → Notifications** lists what was sent, whether it landed, after how many tries, and why not, with a **Send a test notification** button so wiring Slack takes one click. `GET /api/notifications` returns the same history. Set `AGENTICLEDGER_PUBLIC_URL` and every notification about a run or session carries a link straight to it.

**Payload format** (plain JSON; the native shapes carry the same facts):
```json
{
  "type":       "high_cost",
  "message":    "Single call cost $0.1842 exceeded threshold $0.10",
  "value":      0.1842,
  "threshold":  0.10,
  "action_id":  "a1b2c3d4-...",
  "session_id": "run-1",
  "agent_name": "researcher",
  "timestamp":  "2026-04-03T12:00:00+00:00"
}
```

**Alert types:**

| Type | Triggered when |
|---|---|
| `high_cost` | A single call exceeds `AGENTICLEDGER_ALERT_COST_PER_CALL` |
| `high_latency` | A single call takes longer than `AGENTICLEDGER_ALERT_LATENCY_MS` |
| `high_error_rate` | Session error rate exceeds `AGENTICLEDGER_ALERT_ERROR_RATE` |
| `daily_spend` | Daily total spend crosses `AGENTICLEDGER_ALERT_DAILY_SPEND` |
| `budget_exceeded` | A budget limit is hit and `AGENTICLEDGER_BUDGET_ACTION` is `warn` or `both` |
| `run_ceiling_approaching` | A run's spend reaches 80% of its cost ceiling (fired once per run) |
| `loop_flag` | The loop engine raised flags on a call (`repeat_tool_call`, `step_budget_exceeded`, `completion_promise`) |
| `run_complete` | A run's completion promise was seen - the payload carries the full run summary (iterations, cost, tokens, flagged calls) |
| `run_ended` | A run went quiet (no calls for the run gap) - the same summary, so an overnight loop's end is in your channel by morning |
| `run_failed` | A run went quiet and its last iteration ended in an error - the same summary, flagged as a failure |
| `run_blocked` | A run's call was refused at the wall (kill switch, cost ceiling, budget, stop all calls, a model or provider list) - once per run and reason per hour, with the reason |
| `test` | You pressed Send a test notification |

### Team cards - one proxy, many teams

Think allowance cards: you keep the one real provider key, and hand each
team a card of its own. Each card opens the proxy, stamps every call with
the team's name, and can carry its own daily budget - when marketing hits
$10, only marketing gets blocked (with an honest `Retry-After`).

```bash
curl -X POST http://localhost:8000/api/tokens \
  -H "x-agenticledger-api-key: $ADMIN_KEY" -H 'content-type: application/json' \
  -d '{"name": "marketing", "role": "ingest", "budget_daily": 10.00}'
```

The response shows the card once - the ledger stores only its hash. The
team puts it in `x-agenticledger-ingest-key` instead of the shared key;
Reports gains a by-team table with errors, blocks, and spend-today against
each card's allowance. Revoke a card with `DELETE /api/tokens/{token_id}`
and only that team is affected - from that instant the card gets a final
**403** ("the answer is no"), which agents accept without retry storms.
Paste a card into the dashboard's ⚿ panel by mistake and it tells you, in
plain words, that cards open the relay, not the dashboard.

A card can also carry its own allow and deny lists for models and
providers, on top of the fleet-wide `AGENTICLEDGER_ALLOW_MODELS` and
friends. The fleet lists always apply; a card can only narrow them, never
grant a model the fleet denies. Refusals name the rule and the team, and
show up in the by-team table like any other block.

```bash
curl -X POST http://localhost:8000/api/tokens \
  -H "x-agenticledger-api-key: $ADMIN_KEY" -H 'content-type: application/json' \
  -d '{"name": "marketing", "role": "ingest", "budget_daily": 10.00,
       "allow_models": ["gpt-4o", "claude-sonnet-*"], "deny_providers": ["bedrock"]}'
```

**Budgets vs alerts:**
- **Budgets** (`AGENTICLEDGER_BUDGET_*`) - block the call before it reaches the LLM. Agent gets HTTP 429.
- **Alerts** (`AGENTICLEDGER_ALERT_*`) - the call goes through, you get notified after.

**What the webhook receives.** Every alert is one JSON POST with our own field names: `type` (see the table below), `message`, `value`, `threshold`, `action_id`, `session_id`, `agent_name`, `timestamp`. The daily digest (`AGENTICLEDGER_DIGEST_HOUR=8`) is a separate POST with `type: daily_digest`, a ready-to-read `text` block (last-24h spend, cache savings, top models and agents), and `totals`.

**Slack** - paste an [Incoming Webhook](https://api.slack.com/messaging/webhooks) URL (`hooks.slack.com`): each notification arrives as a titled message with the detail and an "Open in Agentic Ledger" link.

**PagerDuty** - use the [Events API v2](https://developer.pagerduty.com/docs/events-api-v2/) URL (`https://events.pagerduty.com/v2/enqueue`) and set `AGENTICLEDGER_ALERT_PAGERDUTY_KEY` to the integration key: notifications trigger incidents with a severity per type (critical for a failed or blocked run, warning for thresholds, info for summaries and digests), a dedup key, and a link to the run.

**Discord** - a channel webhook URL (`discord.com/api/webhooks/...`): a titled embed with the detail and the link.

**Custom** - any HTTP endpoint that accepts a JSON `POST`.

---

## OpenTelemetry export

Agentic Ledger can emit every intercepted LLM call, and every call through the agent tool gateway, as an OTel span to any OTLP-compatible collector: Grafana Tempo, Jaeger, Honeycomb, Datadog, Dynatrace, or any vendor that supports OTLP/HTTP.

**Install the extra** (Docker image includes OTel - no extra step needed when using Docker):
```bash
pip install "agentic-ledger[otel]"
# or
uv add "agentic-ledger[otel]"
```

**Configure:**

| Variable | Default | Description |
|---|---|---|
| `AGENTICLEDGER_OTEL_ENDPOINT` | _(none)_ | OTLP/HTTP base URL, e.g. `http://localhost:4318`. OTel export is disabled when not set. |
| `AGENTICLEDGER_OTEL_SERVICE_NAME` | `agenticledger` | Value of `service.name` in the emitted resource. |
| `AGENTICLEDGER_OTEL_HEADERS` | _(none)_ | Comma-separated `key=value` pairs for auth headers, e.g. `x-honeycomb-team=abc123,x-honeycomb-dataset=llm`. |

**Example - Grafana Tempo:**
```bash
AGENTICLEDGER_UPSTREAM_URL=https://api.openai.com \
AGENTICLEDGER_OTEL_ENDPOINT=http://localhost:4318 \
AGENTICLEDGER_OTEL_SERVICE_NAME=my-agent \
uv run python -m agenticledger.proxy
```

**Example - Honeycomb:**
```bash
AGENTICLEDGER_OTEL_ENDPOINT=https://api.honeycomb.io \
AGENTICLEDGER_OTEL_HEADERS=x-honeycomb-team=YOUR_API_KEY,x-honeycomb-dataset=llm-traces \
uv run python -m agenticledger.proxy
```

**Span attributes emitted (GenAI semantic conventions):**

| Attribute | Source |
|---|---|
| `gen_ai.system` | Provider (`openai` / `anthropic`) |
| `gen_ai.operation.name` | Always `chat` |
| `gen_ai.request.model` | Model ID |
| `gen_ai.request.temperature` | If set |
| `gen_ai.request.max_tokens` | If set |
| `gen_ai.usage.input_tokens` | Tokens in |
| `gen_ai.usage.output_tokens` | Tokens out |
| `gen_ai.response.finish_reasons` | Stop reason |
| `agenticledger.action_id` | Unique call ID |
| `agenticledger.session_id` | Run grouping |
| `agenticledger.agent_name` | From header |
| `agenticledger.user_id` | From header |
| `agenticledger.cost_usd` | Recorded cost |
| `agenticledger.latency_ms` | End-to-end latency |
| `agenticledger.environment` | From header |
| `agenticledger.handoff_from` / `agenticledger.handoff_to` | Agent handoffs |
| `http.status_code` | HTTP status from upstream |

Spans are grouped into traces by `session_id` - all calls in a session appear as one trace in your backend. Parent-child relationships follow `x-agenticledger-parent-action-id`. Error spans (`status_code != 200`) are marked with `StatusCode.ERROR`.

---

## Compliance documents

For a security or privacy review: [docs/compliance](https://github.com/ShekharBhardwaj/AgenticLedger/tree/main/docs/compliance) holds the data-flow diagram, a data-processing description with a DPA annex, the subprocessor statement (none: the software runs where you install it and sends the project nothing), the HIPAA posture, a SOC 2 and ISO 27001 control mapping with evidence for every row, and the support window (the latest minor gets every fix, the previous minor gets security fixes for 90 days). Written to be attached as they are, and honest about what the project does not hold: no SOC 2 report, no ISO certificate, no BAA.

## Compliance export

Every session can be exported as an integrity-tagged audit trail - useful for regulated industries, internal audits, or passing traces to external tools.

```bash
# Machine-readable JSON with an integrity tag over the calls array
curl http://localhost:8000/export/run-1 -o audit-run-1.json

# Printable HTML - open in browser and print to PDF
open http://localhost:8000/export/run-1/report
```

The JSON export carries an integrity tag over the calls array. By default this is a `sha256` **checksum** - it catches accidental corruption but is not a signature (anyone who edits the calls can recompute it). Set `AGENTICLEDGER_EXPORT_HMAC_KEY` to switch to a keyed **`hmac-sha256`** tag, which is tamper-evident: a recipient holding the key can detect any modification, and the tag cannot be forged without the key.

---

## Releasing

The [release workflow](.github/workflows/release.yml) runs when you push a
version tag. Use `vX.Y.Z` for a stable release or `vX.Y.Z-rc.N` for a release
candidate. The workflow also accepts `-alpha.N` and `-beta.N`.

1. CI builds the dashboard, source distribution and wheel once from the
   tagged commit. It checks the package versions and compares the dashboard
   files in both distributions with the original build.
2. The installed wheel runs the Python suite, upgrade checks and browser
   tests. Both Linux image architectures run capture and restart checks
   on SQLite and PostgreSQL.
3. After all checks pass, PyPI receives the tested distributions via
   trusted publishing. GHCR receives the tested multi-platform image with
   its provenance and software bill of materials. The workflow signs the
   digest with Sigstore and optionally mirrors it to Docker Hub.
4. The GitHub release includes both distributions, SHA-256 checksums and
   the image SBOM. Prereleases receive their own image version tag. Only
   stable releases update `latest`, the major.minor image tag and the
   listing in the public MCP directory.

**First-time PyPI setup** (one time only):
1. Go to [pypi.org/manage/account/publishing](https://pypi.org/manage/account/publishing/)
2. Add a new pending publisher:
   ```
   PyPI project name:  agentic-ledger
   Owner:              ShekharBhardwaj
   Repository:         AgenticLedger
   Workflow name:      release.yml
   Environment name:   pypi
   ```
3. Create a `pypi` environment in GitHub: repo → Settings → Environments → New environment → name it `pypi`
4. That's it - no secrets needed

---

## Troubleshooting

**Start here: `agenticledger doctor`.** One command prints the whole truth
of your machine: every install on PATH and who shadows whom, which Python
owns each one and whether it can actually run (wrong-architecture wheels
and missing dependencies caught by a real import probe), what the
background service is serving, and a fix-it command per finding. Most of
the problems below diagnose themselves with it. Add `--fix` and it applies the fixes it names: shadow installs evicted with their own interpreter's pip, the PATH prepend offered for cleanup, then a second diagnostic pass.

**Old version / commands or env vars named `agentledger` (no "ic")** - 
you're running a pre-0.4 release, most likely from a venv that already had
the package installed: plain `pip install agentic-ledger` says "requirement
already satisfied" and does NOT upgrade. Run `agenticledger upgrade` - it
uses the Python environment that owns the install, so there's no guessing
which pip is the right one - then restart. The proxy prints its version on the first line at startup, and
`curl localhost:8000/health` reports it too. Since 0.4.0 everything is named
`agenticledger` - see the migration notes in the CHANGELOG.

**Replay fails with 401 "invalid x-api-key"** - `AGENTICLEDGER_REPLAY_API_KEY`
needs a real provider API key from [console.anthropic.com](https://console.anthropic.com)
(or platform.openai.com). A Claude Code subscription login is **not** an API
key and cannot be used. No key? Replay for free against a local model - see
the [LM Studio guide](https://github.com/ShekharBhardwaj/AgenticLedger/blob/main/docs/integrations/lm-studio.md).

**`incompatible architecture (have 'arm64', need 'x86_64')`** on macOS - your
terminal is running under Rosetta, so Python picks its x86_64 slice while pip
installed arm64 native wheels. Check with `arch` (should print `arm64` on
Apple Silicon). Quick fix: prefix the command with `arch -arm64`. Permanent
fix: uncheck "Open using Rosetta" on your terminal app, use an Apple Silicon
build of your editor, and restart any long-lived `tmux` server.

**`module 'httpx' has no attribute 'AsyncClient'`** - fixed in
`0.3.0-alpha.2`; upgrade with `pip install --upgrade agentic-ledger`.

**Port 8000 already in use** - another proxy instance (or app) is running;
stop it or set `AGENTICLEDGER_PORT`.

**`401 OAuth access token has expired` from Claude Code** - the proxy passed
Anthropic's answer through unmodified; re-authenticate with `claude` →
`/login`. Errored calls are still captured, so you'll see the 401 in the
dashboard.

**`/` answers 404 "Web app not built"** - you're running from a source
checkout without the web-app build. `cd dashboard-app && npm ci &&
npm run build` and restart. PyPI and Docker installs always include the app.

---

## License

MIT

<!-- MCP registry ownership verification -->
`mcp-name: io.github.ShekharBhardwaj/agentic-ledger`
