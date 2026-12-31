# Data flow

Every hop data takes through an Agentic Ledger deployment, what is stored,
and what leaves the box. Solid arrows always happen; dashed arrows happen
only when you configure them.

```mermaid
flowchart LR
    subgraph yours["Your network"]
        agent["Your agents\n(Claude Code, LangChain, any SDK)"]
        proxy["Agentic Ledger proxy\n(the wall: refuse or record)"]
        store[("Ledger store\nSQLite file or Postgres")]
        readers["Dashboard, API, MCP,\nexports, /metrics"]
        people["Your operators\n(browser, curl, MCP client)"]
    end
    subgraph providers["LLM providers you already use"]
        llm["OpenAI, Anthropic, Azure OpenAI,\nBedrock, local models"]
    end
    subgraph optional["Only when you configure it"]
        webhook["Alert webhook"]
        otel["OTLP collector"]
        replay["Replay targets\n(a provider, LM Studio)"]
        tunnel["cloudflared tunnel\n(agenticledger share)"]
        github["api.github.com\n(agenticledger pricing update)"]
    end
    agent -->|"LLM call, unchanged"| proxy
    proxy -->|"forwarded as sent"| llm
    llm -->|"response"| proxy
    proxy -->|"response"| agent
    proxy -->|"capture (full or metadata)"| store
    store --> readers
    readers --> people
    proxy -.->|"alerts, digests"| webhook
    proxy -.->|"spans, audit logs"| otel
    readers -.->|"replayed prompt"| replay
    people -.->|"https"| tunnel -.-> readers
    proxy -.->|"pricing packs (read only)"| github
```

"Forwarded as sent" has one default exception, described under
[What leaves the box](#what-leaves-the-box): the usage option on streamed chat and text completions. The extra usage event that comes back for it is recorded
and kept out of the agent's stream. Every other byte of the response is
relayed as the provider sent it.

## The path every call takes

1. **Agent to proxy.** The agent's base URL points at the proxy. The
   request arrives with the agent's own provider key in its headers.
2. **The wall.** Before anything is forwarded, the proxy either refuses
   the call (stop all calls, allow and deny lists, rate limits, loop
   guards, the per-run kill switch, run ceilings, budgets) or lets it
   through. Every model call refused by one of these controls is recorded with its
   reason. Two refusals happen before a record can be made and leave no
   row: a model call whose body the ledger cannot read, and an address
   with a `.` or `..` segment. Both are answered with 400. Optional
   [gateway rules](../intelligent-gateway.md) can select another model
   at the same upstream. Selected targets and fallbacks also face policy checks.
3. **Proxy to provider.** The request is forwarded to the upstream you
   configured (`AGENTICLEDGER_UPSTREAM_URL`, or routed by wire format
   when unset) with the agent's key, which is used for that request and
   never stored. For opted-in semantic cache lookups the proxy sends
   user text to a configured loopback embedding service without caller
   credentials. A hit returns the cached answer and skips generation.
4. **Capture.** The request and response are normalized and written to
   the store, with cost computed from local pricing packs. Streaming
   responses are relayed as they arrive and captured when complete.
5. **Readers.** The dashboard, the JSON API, the MCP server, the
   compliance export, and `/metrics` read from the store. Reads of
   captured content (a session, a call, a search, the reports, an
   export, an MCP tool call) are audited actions.

**Tool calls.** When the agent tool gateway is configured, an agent's
tool call takes its own path: the agent presents its own credential at
`/agents/mcp/{server}`, the ledger allows or refuses the call, passes an
allowed call to the tool server you configured with the ledger's
credential for that server, and writes an audit row and a record. A
refused call goes nowhere. See [agent governance](../agent-governance.md).

## What is stored

| Setting | What the store holds per call |
|---|---|
| `AGENTICLEDGER_CAPTURE_LEVEL=full` (default) | Model, provider, timestamps, tokens, cost, latency, status, agent and session attribution, the system prompt, the messages, the tool definitions and tool results, the response content and tool calls, loop-inference fields. |
| `AGENTICLEDGER_CAPTURE_LEVEL=metadata` | The same minus every content field: no prompts, no responses, no tools. |
| `AGENTICLEDGER_REDACT=all` or a list (`email,ssn,credit_card,ip,api_key`), plus `AGENTICLEDGER_REDACT_PATTERNS` | Content fields are scrubbed before the write. Redaction is applied to stored data only; the call itself is forwarded untouched. |

Other tables: labels (names, pins, projects, ceilings, icons and colors),
API tokens (a SHA-256 hash of each token, never the token, and the person who owns it), people who signed in (account identifier, email address, name, role, projects), invites (a hash of each link, never the link), the audit
log (who did what, hash-chained), run signatures for loop inference, replay jobs and their steps, evaluation datasets (the expectations, rubrics and questions reviewers enter, kept until the dataset is deleted), answer reviews (reviewer, method, result), queued agent handoffs (encrypted), tool gateway records (for each call an agent makes through the agent gateway: who called, which server and tool, the outcome, the rules that decided, the caller's roles and attributes, and the session, run and user labels; the arguments and the result are kept at full capture only, after redaction), the roles and attributes given to an agent credential, governance approvals, published gateway rules, and monthly usage counters.

What is never stored: the agent's provider key, the master key, the
pairing key (it lives in a 0600 file under `~/.agenticledger`, outside
the database), minted tokens in clear.

## What leaves the box

| Destination | When | What | Off by default |
|---|---|---|---|
| The LLM provider | Every forwarded call | The call, as the agent sent it. One default exception: a streamed chat completion or text completion (`/v1/completions`) that does not say whether it wants token usage is sent with `stream_options.include_usage` added, and the usage event that comes back is recorded and not relayed to the agent. The ledger does not send a request again because of this option. `AGENTICLEDGER_STREAM_USAGE=off` sends every request as written. | No: this is the product |
| Alert webhook | `AGENTICLEDGER_ALERT_WEBHOOK_URL` set | Alert payloads (type, message, value, threshold, ids) and the daily digest (totals, top models and agents). No prompt content. | Yes |
| OTLP collector | `AGENTICLEDGER_OTEL_ENDPOINT` set | One span per call carrying metadata only (provider, model, tokens, cost, finish reason, temperature, max_tokens, session, agent, user and handoff ids), never prompt or response content, and audit rows as log records. One span per tool gateway call too (server, tool, outcome, reason, agent, session, run and user ids, the rules that decided), never arguments or results | Yes |
| Agent tool servers and handoff inboxes | `[agents]` configured, and an agent calls through the gateway | The tool call or handoff the agent sent, to the fixed address you named for that server. The agent's own credential is never passed on | Yes |
| An identity service's key address | `[agents.issuers]` with `keys_url` | A read-only fetch of the service's public signing keys; nothing is sent | Yes |
| Google or GitHub | `AGENTICLEDGER_GOOGLE_CLIENT_ID` or `AGENTICLEDGER_GITHUB_CLIENT_ID` set, and a person signs in | The one-time sign-in code and the ledger's client ID and secret. The account's identifier, verified email address and name come back. No captured data | Yes |
| Replay targets | `AGENTICLEDGER_REPLAY_API_KEY` or `AGENTICLEDGER_REPLAY_*` set, and an operator presses Replay | The captured prompt, re-sent to the target the operator chose | Yes |
| cloudflared | An operator runs `agenticledger share` | Dashboard traffic over an https tunnel the operator opened; ends with `share --stop` | Yes |
| api.github.com | An operator runs `agenticledger pricing update` | A read-only fetch of pricing packs; nothing is sent | Yes |
| PyPI, ghcr.io, Docker Hub | Install and upgrade | Downloads only | At install |

There is no telemetry, no crash reporting, no update check, and no
license server. Block every outbound host except your providers, and
any tool servers and identity services you configured, and the
proxy keeps working.

## Who can read what

A native ledger listens on its own machine only (`127.0.0.1`) unless
you set `AGENTICLEDGER_HOST`. Access is open on the ledger's own machine
and gated everywhere else. "Own machine" means a connection from this
machine, with no forwarding header, that reaches the ledger as `localhost`
or a loopback address. A web page on another site is refused. Details in
[who counts as the local machine](../deployment.md#who-counts-as-the-local-machine).
Remote callers present the auto-generated pairing key, or, when
`AGENTICLEDGER_API_KEY` is set, the master key or a minted token with a
role (`viewer`, `editor`, `admin`; `ingest` opens only the proxy path).
Keys travel in headers only; a key in a URL is refused. Details in the
README under Scoped API tokens and in [SECURITY.md](../../SECURITY.md).

## Leaving

Data leaves the store three ways, all product features, none requiring
database access: `DELETE /api/users/{user_id}` (right to erasure, admin),
`DELETE /api/sessions/{session_id}` and project purge (editor), and the
retention worker (`AGENTICLEDGER_RETENTION_DAYS`). Compliance exports
(`/export/{session_id}`) carry an integrity tag; with
`AGENTICLEDGER_EXPORT_HMAC_KEY` it is a keyed HMAC-SHA256.
