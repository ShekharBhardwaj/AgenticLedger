# Agent governance

A support agent can look up a receipt and ask billing to review it. Only
billing can issue a refund. The gateway verifies the caller's credential
before it lists tools, forwards an MCP call or delivers a handoff.

## Try the example without executing anything

Start `python scripts/replay_demo.py --port 8097` and open
[Settings → Agent permissions](http://127.0.0.1:8097/app#/settings/agents).
Choose each combination and click **Check permission**.

| Agent | Action | Target | Expected |
| --- | --- | --- | --- |
| support | Call a tool | orders/lookup | Allowed |
| support | Call a tool | orders/refund | Denied |
| support | Read a resource | orders/order://terms | Allowed |
| support | Get a prompt | orders/receipt | Allowed |
| support | Send a handoff | billing | Allowed |
| billing | Call a tool | orders/refund | Allowed |

The preview only checks the configured grant. It needs no credential,
does no network delivery and shows a separate warning during an emergency
stop. The preview-only demo cannot issue credentials or dispatch requests.

## Configure a gateway

Set up [dashboard authentication and ingest protection](deployment.md)
and leave audit logging enabled. Install the agent gateway in front of
the tool servers and inboxes you operate. [Restrict direct access to those
backends](commercial-platform.md#prevent-direct-access). Enforcement applies to calls that traverse the gateway. Model
tool declarations, locally executed functions and caller-supplied handoff
labels on ordinary LLM requests remain outside this execution path.

Configure trusted HTTPS destinations in TOML. Give each upstream its own
credential in the deployment secret store. The example references two
environment variables and contains no secret values. Replace both example
URLs before starting the service.

```toml
[agents]
preview_only = false

[agents.servers.orders]
url = "https://orders.example.org/mcp"
key_env = "AGENTICLEDGER_AGENT_SECRET_ORDERS"

[agents.identities.support]
tools = ["orders/lookup"]
resources = ["orders/order://terms"]
prompts = ["orders/receipt"]
handoffs = ["billing"]

[agents.identities.billing]
tools = ["orders/lookup", "orders/refund"]

[agents.identities.billing.inbox]
url = "https://billing.example.org/inbox"
key_env = "AGENTICLEDGER_AGENT_SECRET_BILLING"
```

Alternatively, set `AGENTICLEDGER_AGENTS` to the agents table as JSON.
Restart the proxy after changing policy and use identical settings on all
replicas. Without configured identities execution stays off. Use
`preview_only = true` to review a configuration with dispatch disabled.

- Identity and server IDs begin with a lowercase letter and use lowercase
  letters, digits, underscores and hyphens. Maximum length is 63.
- Tool grants match an exact, case-sensitive `server/tool` pair. Each
  handoff is one-way and requires an inbox on the recipient. Missing
  grants deny access. A receiver cannot send back without its own grant.
- Endpoints cannot contain user credentials, queries or fragments. An
  inbox needs a bearer credential. An MCP destination can omit `key_env`
  for a server that authenticates the gateway through its network.
- The gateway sends only the configured destination credential. Caller
  headers, cookies and MCP session IDs stay separate. Redirects and
  automatic delivery retries are disabled.

## Issue and revoke agent credentials

Use **Settings → Agent permissions**, select an agent, expand **Manage
credentials** and choose **Issue 24-hour credential**. Save the displayed
token in the agent's secret store. The display clears after one minute.
Only the token hash is stored. Issue a replacement, update the agent, then
choose **Revoke** on the previous credential. Revoke old credentials before
reusing an identity name. A policy change applies to all its active keys.

Credential management requires a fleet administrator without a project
scope. This also applies to the existing token management API.

| Request | Purpose |
| --- | --- |
| `GET /api/agents` | Read permissions and unexpired credential IDs |
| `POST /api/agents/support/preview` | Test `{"kind":"tool","target":"orders/refund"}` or `{"kind":"handoff","target":"billing"}` |
| `POST /api/agents/support/credentials` | Issue one token with `{"hours":24}`. Range 1–720, default 24. |
| `DELETE /api/tokens/{token_id}` | Revoke a credential |

Pass the resulting token in `Authorization: Bearer <agent-token>` from a
server process. Browser origins and query strings are refused. The token
confers no dashboard, trace-reading or general model proxy privileges.
Use `GET /agents/me` to check the authenticated identity and its grants.

## Connect a tool client

Point the agent's MCP client at `/agents/mcp/orders` with its bearer token.
The existing `/mcp` endpoint continues to serve ledger queries to readers.
The gateway supports a subset of the MCP
[2025-06-18 HTTP transport](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports)
for [tools](https://modelcontextprotocol.io/specification/2025-06-18/server/tools),
[resources](https://modelcontextprotocol.io/specification/2025-06-18/server/resources)
and [prompts](https://modelcontextprotocol.io/specification/2025-06-18/server/prompts).
It accepts one JSON-RPC message per POST and supports initialization, ping,
`tools/list`, `tools/call`, `resources/list`, `resources/read`, `prompts/list`
and `prompts/get`. The gateway advertises only granted capabilities.
Resource grants use the complete URI after the server prefix. Read results
must match that URI. Prompt grants use exact names and arguments must be
strings. Keep secrets out of resource URIs and validate argument values
and embedded data at the server. Treat backend content as untrusted.
For finite catalogs, add `templates = ["orders/order://{id}"]` to the
identity alongside exact grants such as `resources = ["orders/order://4821"]`.
`resources/templates/list` returns these templates. The gateway advertises
[completions](https://modelcontextprotocol.io/specification/2025-06-18/server/utilities/completion)
when available. `completion/complete` returns only granted IDs matching the
prefix. Each ID consists of letters, digits, underscores or hyphens. Every
read still requires an exact grant. Subscriptions, standing streams,
server-initiated requests and persistent client sessions remain unsupported.

After initialization, an example request body is

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"lookup","arguments":{"order":"7332"}}}
```

Discovery filters the upstream catalog to the agent's grants. Calling a
hidden tool directly returns JSON-RPC error `-32003`. Each operation opens
its own upstream session. JSON replies and individual responses from SSE
streams are supported. Discovery is limited to ten upstream pages. The
gateway caps incoming bodies at 256 KiB, each upstream result at 2 MiB,
and an operation at 30 seconds. Tool arguments still need validation by
the tool server, including any transaction-specific approval requirements.

## Send a handoff

Send `POST /agents/handoff/billing` with the support credential and
`{"message":"Please verify the refund on order 7332."}`. The gateway
sets the sender, recipient and delivery ID itself. The inbox authenticates
the configured bearer credential and receives a JSON object with `id`,
`from`, `to` and `message`. A successful inbox response produces HTTP 202
with the ID and recipient. Acceptance does not confirm completion of the
recipient's work. Direct HTTPS delivery makes one attempt.

## Queue handoffs for an offline recipient

Replace the recipient's entire inbox table with this configuration.

```toml
[agents.identities.billing.inbox]
mode = "queue"
```

Generate a Fernet key once with `cryptography.fernet.Fernet.generate_key()`
and inject it as `AGENTICLEDGER_HANDOFF_KEY` on every replica. Store it
separately from the database. Drain pending deliveries before rotating it.

1. Send the same handoff request with an `Idempotency-Key` header. Generate
   a unique random key per message, using 1–128 letters, digits, dots,
   underscores or hyphens. Retry an uncertain send with that same key.
   The gateway returns HTTP 202 after persisting the encrypted envelope.
   Reusing the same sender, recipient and key with different content returns 409.
2. As billing, POST to `/agents/inbox/claim` with the recipient credential.
   A response of `{"delivery":null}` means no available work. Back off
   before polling again. Otherwise `delivery` includes the envelope,
   a lease and its expiry in Unix seconds. The current sender grant must
   still allow delivery. An operator stop blocks sending and claiming.
3. Process idempotently by delivery ID. POST `{"lease":"<lease>"}` to
   `/agents/inbox/<id>/ack` within 60 seconds. Acknowledgment clears the
   ciphertext. An expired lease allows redelivery and an old lease returns
   409. Acknowledgments remain possible during a stop.

The queue expires messages and deduplication records after 24 hours,
with cleanup on the next queue operation. Retry and process within this
window. The database retains routing metadata in plaintext. Bound queue
traffic at ingress and monitor storage and recipient availability.

## Audit and failure handling

Use **Settings → Governance → Audit report** for aggregate
counts, and the audit trail for individual actors, actions and targets.
The gateway omits message bodies, arguments, results and credentials from
its audit events. An audit write is required before credential issuance
and delivery. Revocation and emergency stops are rechecked before outbound
requests. They cannot recall work a backend has already accepted.

A failed dispatch or timeout can leave an unknown outcome. Check the
destination before repeating a side-effecting request. Model budgets and
model rate limits are separate from tool execution. Configure limits at
the ingress and the receiving service.

## Connect an A2A client

This integration uses [A2A 0.3 JSON-RPC](https://a2a-protocol.org/v0.3.0/specification/)
for text handoffs. Set `a2a_url = "https://gateway.example.com"` under
`[agents]` to enable inbound discovery and messaging. Use the deployed
public base URL. Keep the sender's existing handoff grants. Both operations
require that sender's agent bearer credential.

1. Read `GET /agents/a2a/billing/.well-known/agent-card.json`. The card
   advertises text delivery and the configured endpoint.
2. POST this JSON to `/agents/a2a/billing` with the same credential.

```json
{
  "jsonrpc": "2.0",
  "id": "request-1",
  "method": "message/send",
  "params": {
    "message": {
      "messageId": "order-7332-review",
      "kind": "message",
      "role": "user",
      "parts": [{"kind": "text", "text": "Please verify the refund for order 7332."}]
    }
  }
}
```

3. A direct recipient returns a delivery receipt. For a queued inbox, the
   message ID is the delivery deduplication key. Save the returned task ID.
   Use `tasks/get` or `tasks/cancel` with `params` containing that ID as
   `id`. Tasks are visible to the sending identity for up to 24 hours.
   Only unclaimed deliveries can be canceled. Completed means acknowledged
   by the recipient. Check business completion separately.

To forward to an external A2A agent, set `mode = "a2a"` alongside the
recipient inbox's fixed HTTPS URL and dedicated key variable. The gateway
sends a fresh user message via `message/send` and checks acceptance. The
remote task remains at that service. Direct delivery lacks the queue's
deduplication guarantees. This profile excludes streaming, push callbacks,
multi-turn contexts, attachments and long-running business task orchestration.
