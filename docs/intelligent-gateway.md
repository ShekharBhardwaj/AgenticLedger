# Intelligent gateway

For provider credentials, cross-provider failover, managed chat policies and monitored trials,
start with [Managed chat](managed-gateway.md). This page covers pass-through routing.

The proxy normally forwards the requested model. Optional rules let you run
a controlled model trial, use a fallback when capacity runs out, and reuse
answers to repeated FAQ questions. A [cost recommendation](cost-optimization.md)
never activates a route. Review the evidence and choose the traffic share.

## Try the simulated support desk

**Goal** — Keep answering customers when a model is busy, then test a
cheaper model on a share of the traffic. You can do the entire exercise
in your browser. No provider key or paid model requests are needed.

[Start the temporary support desk](dashboard.md#try-the-support-desk-demo),
then open [Gateway](http://127.0.0.1:8097/app#/gateway). Check for the
**Demo · simulated models** badge. The two rules use the same alias,
`support-auto`. The first matching rule handles the request.

| What you want to test | What to do | Expected result with the initial rules |
| --- | --- | --- |
| What happens if a model is busy? | Choose **Run demo request** once. | Rule 1 tries `demo-busy`, gets HTTP 429 and falls back to `demo-original`. One request took two attempts. No order tool runs. |
| How does the gateway choose a rule? | Choose **Preview request**. Keep OpenAI and `support-auto`. Toggle **Includes tools**. | With tools, rule 1 wins. Without tools, rule 2 wins. The counters stay unchanged. |
| Does the configured split work? | Choose **Test traffic split**. | Four simulated replies use rule 2. Three come from `demo-balanced` and one from `demo-original`. |

![The Gateway screen after one order lookup. The first rule shows one fallback attempt and the second shows a 75 and 25 percent split.](gateway-routes.png)

### Change the split and undo it

1. Choose **Edit** on the second rule. Keep the two target model names.
2. Change the first weight from `3` to `1`. Leave the other weight at `1`.
   Both targets should show 50%. Weights describe relative shares.
3. Choose **Review changes**. Expand **Preview a request against these
   changes** and clear **Includes tools**. You should see rule 2 and the
   proposed 50/50 split. The live rule is still 75/25.
4. Choose **Publish version 1** on a fresh demo. Choose **Test traffic split**
   again. You should see two replies from each model.
5. Open **History → Restore startup → Review changes**. Confirm that the
   proposed second rule is 75/25 before choosing **Publish version 2**.
   Both revisions remain in history.

![The review screen shows the proposed 50/50 split and the rule selected for a request without tools.](gateway-review.png)

If your version numbers differ, use the next number shown. You can start
over with a new temporary demo. The demo buttons appear only on the
simulated server. Regular dashboards offer **Preview request** without
dispatching a model call.

### Optional command line test

With the initial rules active, send the following request once. The demo provider rejects the first model
with HTTP 429. The gateway tries the configured fallback and returns the
order lookup requested by the second model. No tool runs.

```sh
curl -i http://127.0.0.1:8097/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'x-agenticledger-session-id: gateway-5183' \
  -d '{"model":"support-auto","messages":[{"role":"user","content":"Where is my order 5183? Will it arrive on Friday?"}],"tools":[{"type":"function","function":{"name":"lookup_order","parameters":{"type":"object"}}}]}'
```

Look for `x-agenticledger-model: demo-original` and
`x-agenticledger-attempts: 2`. Now send four requests without tools.

```sh
for i in 1 2 3 4; do
  curl -sS -D - -o /dev/null http://127.0.0.1:8097/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -H "x-agenticledger-session-id: gateway-answer-$i" \
    -d '{"model":"support-auto","messages":[{"role":"user","content":"Where is my order 5183? Will it arrive on Friday?"},{"role":"assistant","content":"The carrier confirmed Friday."}]}' | grep -i x-agenticledger-model
done
```

Choose **Refresh gateway**. With no other traffic, three additional attempts
go to demo-balanced and one to demo-original. The demo leaves caching off.

## Set up a route for your application

Open **Gateway** with fleet administrator access. On a default local
installation the [Gateway page](http://127.0.0.1:8000/app#/gateway) is
on port 8000. Existing **Settings → Gateway** links open the same page.

1. **Providers & models** shows the provider formats and targets referenced
   by your rules. Check the upstream and fleet policies. Confirm model IDs,
   tool capabilities, prices and availability with the provider.
2. Under **Routes**, choose **Add route**. Select the API format the client
   uses. Enter the requested model or an alias such as `support-auto`.
   Your application sends this name in the request's `model` field.
3. Set the matching conditions. For example, choose **Without tools** and
   enter `4096` bytes for a small-request trial. Leave the byte limit empty
   for any size.
4. Enter a primary model with weight `9`. Choose **Add target**, enter the
   trial model and give it weight `1`. This assigns a 10% target share.
   Optionally enter distinct fallback model IDs in retry order.
5. Choose **Add rule** for a general rule with the same alias and provider,
   any tool mode, no size limit and one primary model. Use the arrows to
   put the general rule last. Without a match, the proxy forwards the
   requested name unchanged. Providers may reject an unknown alias.
6. Choose **Review changes**. Fix any unreachable rules or conflicts with
   fleet policy. Preview representative requests with and without tools.
   A routing preview cannot verify provider availability, credentials,
   runtime budgets or team-specific permissions.
7. Publish when ready. Send a controlled request from your application,
   check **Routes** and inspect the trace. Provider charges can apply.
   **Refresh every 5 seconds** updates traffic counts while the page is in use.

## Publishing and rollback

- Editing is local to the page. Leaving Gateway discards unsaved edits.
  Review shows the complete proposed rule list and lets you expand the
  current version for comparison. An empty list disables all routing rules.
- A publish saves the rules and audit event in one transaction. Audit logging
  must be enabled. The active proxy applies the new version to subsequent
  routing decisions without a restart. Requests already assigned to a pool
  keep their original model and fallback order.
- A publish resets rule counters, weighted rotation and the local answer
  cache. Process-wide gateway metrics continue accumulating until restart.
- Published rules in SQLite or PostgreSQL take precedence over startup
  routes on subsequent starts. The startup configuration still supplies
  provider connections, credentials, fleet policy and the embedding service.
  Keep cache configuration available while a published rule uses it.
- **History** lists the latest 50 revisions. **Restore version** copies a
  saved snapshot. **Restore startup** returns control to the current startup
  rules. Both operations require review and create a new revision. Check
  current policies, models and pricing before restoring an old version.
- If another administrator publishes first, reload and reapply your changes
  to their version. The ledger refuses stale updates. If a connection drops
  during publication, check History before retrying.
- Use [one active proxy](deployment.md) per ledger. A new active process
  loads the saved revision at startup. Independently running workers do
  not synchronize live changes.

## Team keys and provider credentials

In **Team keys**, choose a team name and expiration. Optionally limit the
provider, allowed models and daily spend. Include the requested alias, targets
and fallbacks in any allow list. Fleet restrictions still apply. Choose
**Issue team key**, save it securely and select **Hide key**. The value
disappears after one minute. **Revoke** disables the selected key immediately.

Send a team key as `x-agenticledger-ingest-key` alongside the provider's
usual credentials. It authorizes relay access and attributes spend to a team.
It cannot sign in to the dashboard or authenticate with the model provider.
Set `AGENTICLEDGER_INGEST_KEY` to require authentication on the relay.
Otherwise callers can omit a team key. See [team budgets](../README.md#team-cards---one-proxy-many-teams)
and the [deployment checklist](deployment.md).

## Routing API

Use fleet admin authentication and `Content-Type: application/json` for
writes. Start with `GET /api/gateway`. Its `version` is the current revision.
Each result in `routes` includes a `rule`, attempt counts and statistics.

| Request | Result |
| --- | --- |
| `POST /api/gateway/preview` | Validate the entire proposed rule list and return warnings. No model calls or saved changes. |
| `POST /api/gateway/publish` | Validate again, save and activate a new revision, and return its version. |
| `GET /api/gateway/history` | Return the most recent revision numbers, dates, actors, rule counts and restoration sources. |

Example draft for an initial revision in the simulator. This replaces the
whole rule list if published. To edit one rule, include the other rules too.
Send only rule objects in the array. Omit runtime statistics.

```json
{
  "version": 0,
  "routes": [
    {"provider":"openai","model":"support-auto","tools":true,"targets":{"demo-busy":1},"fallbacks":["demo-original"]},
    {"provider":"openai","model":"support-auto","targets":{"demo-balanced":1,"demo-original":1}}
  ]
}
```

Send the same payload to preview and publish. For a restoration, use
`{"version":1,"restore":0}` to restore startup rules, or a positive saved
revision as `restore`. HTTP 409 means your base version is stale. HTTP 503
during a write can indicate unavailable audit logging. Requests are limited
to 1 MiB and 128 rules.

## Configure a trial

For file-managed deployments, use startup routing. Add these rules to `agenticledger.toml`, substitute models available through
your upstream, restart the ledger and request the model `support-auto`.
The weights below send one in ten short, tool-free calls to the trial model.
Check your model capabilities and prices before sending real traffic.

```toml
[[gateway.routes]]
provider = "openai"
model = "support-auto"
tools = false
max_bytes = 4096
targets = { "gpt-4o" = 9, "gpt-4o-mini" = 1 }
fallbacks = ["gpt-4.1-mini"]

[[gateway.routes]]
provider = "openai"
model = "support-auto"
targets = { "gpt-4o" = 1 }
```

- The first match wins. Match an exact, case-sensitive requested model and
  provider. OpenAI supports Chat Completions and Responses. Anthropic supports
  Messages. The standard POST paths participate, including run-prefixed paths and the other addresses the ledger records the same calls at (without `/v1`, under `openai/` or `anthropic/`, and `/engines/<model>/...`). Replay, token counting, Azure deployment paths and Bedrock bypass
  these rules. Unmatched calls keep the requested model, so give a synthetic
  alias an unconditional final rule.
- Optional `max_bytes` measures the complete incoming body in bytes.
  `tools` checks for nonempty tools or functions. Omit either condition
  to accept all sizes or both tool modes.
- Use 1–16 target models with positive integer weights up to 10,000.
  Smooth weighted round robin chooses one primary per matching request.
  Shares are per process, independent of latency. A caller can receive
  different models within one session. Cache hits and blocked requests
  can make actual upstream attempts differ from the configured shares.
- Configure up to three separate fallback models in order. Connection
  failures before sending, HTTP 429, 502, 503, 504 and 529 can trigger
  fallback. Authentication errors, read/write timeouts and partial streams
  end the attempt. A failed provider or intermediary can still charge
  for work. The ledger records the final attempt as one call, with total
  elapsed latency. Check upstream billing before enabling retries for
  expensive or stateful work.
- All attempts keep the same upstream, provider credentials and API format.
  Fleet and team policy must allow the requested name, selected model and
  fallbacks. Budget admission reserves the highest estimated cost in that
  sequence. The gateway checks for operator stops before retrying.
- To roll back file-managed routing, send the original model name again or set its weight as the
  only target and restart. Removing the rule while callers still use a
  synthetic alias forwards that alias unchanged.

For startup settings, `AGENTICLEDGER_GATEWAY` accepts the gateway table as JSON and overrides
the file. For example, a single-model rule looks like this.

```json
{"routes":[{"provider":"openai","model":"support-auto","targets":{"gpt-4o":1}}]}
```

## Optional semantic caching

Use this only for stable public FAQs with low consequences for a wrong
answer. Similarity can miss changes in names, dates, instructions or intent.
Keep personalized, dynamic and consequential answers out of the cache.
A hit bypasses provider authentication and moderation until expiry.
Use a trusted client that sets the user and session IDs, and clear the
cache if an upstream credential or access policy changes.

Add a dedicated rule and configure a trusted local embedding server.
The service must accept an OpenAI-compatible `POST /v1/embeddings` on
IPv4 loopback. Replace the example model and port with your local values.

```toml
[[gateway.routes]]
provider = "openai"
model = "public-faq"
targets = { "gpt-4o-mini" = 1 }
semantic_cache = true

[gateway.cache]
model = "local-embeddings"
port = 8081
threshold = 0.99
ttl_seconds = 60
capacity = 128
```

Send `x-agenticledger-cache: semantic`, explicit `x-agenticledger-user-id`
and `x-agenticledger-session-id` headers and an authorization, API or ingest
key. Only non-streaming Chat Completions with one plain user message
(up to 2,048 characters), explicit temperature zero and optional output
limits qualify. Queries, cookies, idempotency keys, client Cache-Control,
tools, system messages, metadata-only capture and enabled redaction bypass
the cache.

The local embedding service receives the text and embedding model on each
eligible lookup. It receives no caller headers. Use an offline service with
appropriate logging settings. A failed lookup proceeds to the primary model.
Scope includes a digest of headers other than content length, path, options,
selected model, numeric terms and common English negations. Within that scope
the highest cosine similarity must reach the threshold (0.9–1). Evaluate
the threshold on representative paraphrases and near misses.

The worker holds normalized vectors and short completed primary answers in
memory. Entries expire after 1–3,600 seconds, with a limit of 1–1,024 entries.
Oldest entries leave first. A hit returns a new chat completion ID with zero
generation tokens and cost. Local embedding compute is excluded. Clearing
the cache, erasing users or sessions, purging stored calls and restarting
invalidate entries. The normal ledger retention policy still applies to
captured calls.

## Observe traffic

Routed responses include `x-agenticledger-model`,
`x-agenticledger-attempts` and `x-agenticledger-cache` (hit, miss or
bypass). A hit has zero upstream generation attempts. Fleet administrators
can inspect `GET /api/gateway` and clear this worker's cache with
`DELETE /api/gateway/cache` from **Gateway → Routes**. The latter is audited.
`/metrics` includes aggregate `agenticledger_gateway_*` counters for
routed requests, fallback attempts, hits, misses and embedding errors.
Counters and rotation state reset on restart.
