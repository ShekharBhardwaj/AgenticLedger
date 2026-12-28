# Architecture

The [managed chat endpoint](docs/managed-gateway.md) is the only path that supports
active-active model dispatch across standalone workers. It adds a strict text
contract and provider translation around the existing policy, admission and
capture path. PostgreSQL serializes per-route trial transitions and shared
limits. No database lock spans a provider request.

For the ordinary proxy, a standalone process or an active tenant replica owns live dispatch.
The model relay, replay workers and agent gateway use separate credentials
and policies. The dashboard can read traces, change policy and initiate
replays. The ledger stores operational state, audit evidence and optional
usage counters. See the [production readiness review](docs/production-readiness.md)
for recovery boundaries and deployment checks.

## The shape of a call

```mermaid
flowchart LR
    A[Your agent<br/>Claude Code · BMAD · OpenClaw · any] -->|base URL points here| P

    subgraph P[Agentic Ledger proxy]
        direction TB
        D[detect.py<br/>who is calling: framework,<br/>agent, session fingerprints] --> W
        W[the walls<br/>budgets · team cards · kill switch<br/>rate limits · loop circuit breaker] --> F
        F[forward<br/>wire-format aware routing:<br/>Anthropic-shaped → Anthropic,<br/>OpenAI-shaped → OpenAI,<br/>explicit upstream wins] --> N
        N[normalize.py<br/>both wire formats →<br/>one canonical record] --> C
        C[capture<br/>record results and count write failures]
    end

    P -->|provider response or opted-in cache hit| A
    F <--> U[Provider<br/>OpenAI · Anthropic · gateway · local]
    C --> S[(store.py<br/>SQLite or Postgres,<br/>one contract, two dialects)]
```

A tool call takes a second, separate path. The agent presents its own
credential at `/agents/mcp/{server}`. The tool gateway checks who is
calling, allows or refuses the call by lists or rules, passes an allowed
call to the tool server and writes the audit entry and the record. It
never performs the tool's work and never holds a call for later. See
[agent governance](docs/agent-governance.md).

Admission checks run before provider dispatch. A blocking budget returns
503 if the ledger cannot establish current spend. Capture failures after
dispatch increment a counter and preserve the provider response.

## The readers

```mermaid
flowchart LR
    S[(store)] --> DB[dashboard SPA<br/>dashboard-app/, served at /]
    S --> API[REST API<br/>app.py routes under /api]
    S --> MCP[MCP server<br/>mcp.py: stdio + POST /mcp,<br/>agents query their own ledger]
    S --> REP[reports.py<br/>spend, models, agents,<br/>percentiles, cache savings]
    S --> RPL[replay.py<br/>re-ask captured moments<br/>on another model, graded]
    S --> AL[alerts.py<br/>webhooks: thresholds,<br/>daily digest]
    OT[OTLP ingest<br/>otlp_ingest.py: the side door for<br/>SDKs that export OpenTelemetry] --> S
```

## Module map

| Module | Owns | Change it when |
|---|---|---|
| `proxy/listeners.py` | Local HTTP and HTTPS lifecycle, URL query filtering and dashboard route limits | [Local TLS](docs/deployment.md#tls-terminate-in-front-of-the-proxy) |
| `proxy/managed.py`, `proxy/platform_admin.py` | Tenant manifests, account binding, usage counters and statement signatures | [Commercial platform](docs/commercial-platform.md) |
| `proxy/agents.py`, `proxy/agent_transport.py`, `proxy/inbox.py` | Agent credentials, MCP grants, HTTPS handoffs and encrypted queued delivery | [Agent governance](docs/agent-governance.md) |
| `proxy/agent_policy.py`, `proxy/agent_tokens.py` | Rules on roles and attributes for the tool gateway, and checking signed tokens from trusted identity services | [Entitlements](docs/agent-governance.md#entitlements-by-role-and-attribute) |
| `proxy/agent_sessions.py`, `proxy/tool_record.py` | Sessions kept open with a tool server that opts in, and the record of what each tool call sent and returned | [Kept sessions](docs/agent-governance.md#a-tool-server-that-keeps-a-session) and [the record](docs/agent-governance.md#the-record-of-each-tool-call) |
| `proxy/cluster.py`, `proxy/kubernetes.py` | Tenant database checks, PostgreSQL leadership, active-only ASGI dispatch and Kubernetes manifest generation | [Tenant isolation and failover](docs/tenant-clusters.md) |
| `proxy/governance.py`, `proxy/governance_store.py` | Policy matching, shared budget reservations, atomic approvals and audit writes | [Enterprise governance](docs/enterprise-governance.md) |
| `proxy/gateway.py`, `proxy/gateway_cache.py` | Optional same-upstream model pools, ordered fallback and worker-local semantic reuse | [Gateway rules and lifecycle](docs/intelligent-gateway.md) |
| `proxy/app.py` | HTTP surface: proxying, walls, most `/api` routes (agents, datasets, governance, gateway admin, platform admin and the managed endpoint register their own) | new endpoint, new enforcement |
| `proxy/store.py` | persistence, two dialects behind one contract (`_pg_plain` keeps them identical) | schema, queries; always both dialects, CI runs the full suite on real Postgres |
| `proxy/detect.py` | zero-config fingerprints (Claude Code, BMAD, OpenClaw) | teaching a new framework; `POST /api/redetect` backfills history |
| `proxy/providers/` | one adapter per wire format (OpenAI chat, Anthropic, Responses API), each with its attribution story; the registry answers every dispatch question | adding a provider, provider API shape changes |
| `proxy/canonical.py` | wire content → stable meaning: the volatile-content table, the stable view every identity signal reads | a client salts its requests in a new way |
| `proxy/normalize.py` | canonical record dataclasses and the historical entry points, now shims over the registry | rarely |
| `proxy/pricing.py` + `pricing_data/*.json` | cost math + the price packs (plain JSON, PR-friendly) | new model, price change: see docs/pricing.md |
| `proxy/loops.py` | run grouping, thread stitching, loop pathology flags | loop detection behavior |
| `proxy/replay.py` | single-call and whole-run replay, cross-provider translation, report cards | replay behavior, grading |
| `proxy/reports.py` | aggregation for the Reports tab and digests | new report figure |
| `proxy/alerts.py` | webhook firing | new alert type |
| `proxy/otlp_ingest.py` | OTLP JSON + protobuf → calls | new OTel mapping |
| `proxy/mcp.py` | the six MCP tools, both transports | agent-facing querying |
| `config.py` / `service.py` / `cli.py` | toml config, background service, `agenticledger` CLI | operator experience |
| `connect.py` | one-command framework wiring | new framework connector |
| `dashboard-app/` | the React SPA (built into `proxy/static/`) | anything visual |

## Design rules the code holds itself to

- **Separate admission from capture.** Required approvals, blocking budgets
  and leadership checks can refuse dispatch. Once the provider responds,
  a storage outage must remain visible without rewriting the answer.
- **One store contract.** SQLite and Postgres return byte-identical
  shapes; CI runs the entire suite against real Postgres so they cannot
  drift. Ids are opaque TEXT everywhere (a lesson learned twice).
- **Zero config is literal.** No upstream configured means routing by
  wire format; no database configured means the home path (`~/.agenticledger/agenticledger.db`), except that an existing `agenticledger.db` in the current folder stays in use while the home one is missing or empty. An
  explicit setting always wins over cleverness.
- **Red means the agent broke.** The ledger's own refusals are amber
  `blocked:`, provider hiccups are `transient:`, client probes are
  `probe:`; none of them count as errors anywhere.
- **Fixes ship as product.** Data corrections are endpoints and
  migrations with tests and audit logs, never hand-run SQL.
- **Measured, not promised.** Performance and cost-math claims trace to
  `scripts/loadtest.py`, the golden pricing tests, and docs/accuracy.md.

## Where the bodies are buried (honest limitations)

- Replay is answer-only: nothing a replayed model says is executed, and
  each step is graded inside the original run's context. See
  [docs/replay-evaluation.md](docs/replay-evaluation.md) for why that is the honest design.
- Only the active tenant replica serves requests. Its standby reloads
  stops and loop checkpoints before becoming Ready. Independent standalone
  processes still have separate in-memory stop sets.
- Loop inference is heuristics over traffic. It is deliberately
  conservative and flags rather than concludes.

## UI honesty rules

Written during the 0.10 design review (docs/design/0.10-everywhere-live.md)
and promoted here as promised; every dashboard change can be reviewed
against them:

1. Derived state must not freeze: anything computed from "now" (ago
   strings, activity-derived statuses) re-renders on the live-updates
   heartbeat even in silence.
2. An aggregate that collapses N things states N: no row may show one
   item while holding five.
3. A renamed thing shows its identity: custom names never hide raw ids.
4. Controls say what they do to the system, not what the user hopes:
   block/allow wording over stop/resume.
5. Colors are judgments: green and red only where less or more is
   genuinely better or worse; shape metrics stay neutral. Amber means
   refused on purpose; red means broken.
6. Mutations update every visible copy of the state in the same render.
7. One state, one place: the same fact is never rendered twice in
   different words (added after 0.10's live panel briefly disagreed
   with the status badge beside it).
