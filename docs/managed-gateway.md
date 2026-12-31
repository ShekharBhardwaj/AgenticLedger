# Managed chat gateway

Give each app a revocable team key. The app sends text to a route such as
`receipt`. Agentic Ledger checks the team, applies the rules, picks a
model and attaches a server-side credential for that provider. A route can
have up to four regular targets and one trial candidate.

## Try the whole workflow without provider charges

[Build and launch the demo](dashboard.md#try-the-support-desk-demo).
Open [Overview](http://127.0.0.1:8097/app#/overview) and look for the
**Demo · simulated models** badge. The examples use two team keys, the real
admission and capture paths, and simulated upstream responses.

1. **Check return window.** Support has a $2 daily budget. The order arrived
   12 days ago, leaving 18 days under a 30-day policy. A correct answer gives
   the trial a baseline for estimating savings.
2. **Simulate outage.** Finance has $1. Its primary model returns HTTP 429.
   The backup excludes $6 postage and refunds $89. Expect two attempts the
   first time. During the next 30 seconds, the gateway skips the busy model.
3. **Test blocked prompt.** Open **Security** and check the incident. Try
   **Simulate policy** on the sample email. The simulation calls no model.
4. Return to **Overview**, choose **Start demo trial**, then **Send order
   4822**. The dates are the same. The cheaper model says 2 days, which
   fails the required phrase. The answer is withheld. Send 4822 again to
   see the original model give 18 days. **View trace** shows which answer
   was withheld and how much it cost. The first failed sample shows a
   small negative saving because the provider still billed for that attempt.
   **Repeat demo trial** becomes available after recovery.
5. Open **Traces** for the captured calls or **Evaluations** to compare
   replies against the [separate support dataset](dashboard.md#try-the-support-desk-demo).
   Stop the demo process to discard its temporary database.

## Configure your own provider

Use [the sample TOML](../examples/managed-gateway.toml) on a machine where
you have installed the proxy. Verify model access and pricing first. The
example is a **narrow receipt acknowledgment** where every answer must
contain “Order received”. Never use a fixed phrase test for arbitrary chat.

Set `AGENTICLEDGER_API_KEY` for dashboard administration,
`AGENTICLEDGER_INGEST_KEY` for the ordinary relay and
`AGENTICLEDGER_MODEL_SECRET_PRIMARY` for this provider. Give each a distinct
value through your secret manager. Each accepts a `_FILE` variant containing
the path to a mounted secret. Keep secrets out of the TOML. Rotate a provider
secret by updating its source and restarting the workers.

```sh
export AGENTICLEDGER_CONFIG="$PWD/examples/managed-gateway.toml"
export AGENTICLEDGER_HOST=127.0.0.1
export AGENTICLEDGER_PORT=8000
python -m agenticledger.proxy
```

1. Open [Overview](http://127.0.0.1:8000/app#/overview) with fleet admin
   access. **Test connection** lists the provider catalog. A 200 confirms
   catalog access only. A restricted key may have inference permission
   without catalog access. Periodic checks use the same read-only request.
2. Open **Gateway → Team keys**. Create an ingest key named exactly
   `Support`. Set expiry and a daily budget. Optional model restrictions
   must permit the alias and every potential model, including the candidate.
   Provider restrictions must permit every possible destination. Each key
   bearing the same name shares that team's spend history. Keep limits
   consistent across key rotations. Copy the key once into your app's
   secret store as `LEDGER_TEAM_KEY`.
3. Send a small paid test request. The example uses loopback. Use a private
   TLS ingress for remote clients.

```sh
curl -i http://127.0.0.1:8000/ai/v1/chat/completions \
  -H "Authorization: Bearer $LEDGER_TEAM_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"receipt","messages":[{"role":"user","content":"Acknowledge my order with the words Order received."}],"max_tokens":32}'
```

Use `/ai/v1` as an OpenAI-style client base URL. Only POST chat completions
are supported here. Supply alternating user and assistant text messages,
optionally preceded by one system message. End with a user message.
The supported options are `temperature` from 0 to 1, `max_tokens` (or
`max_completion_tokens`) from 1 to 16,384 (default 512), `stream`,
`stream_options` and, on routes that allow them, tools. Provider limits still
apply. Images, extra options, browser origins and query strings are rejected.

**Options a model does not take.** Some newer OpenAI and Anthropic models
refuse a temperature, and some of OpenAI's take tools here only without
reasoning. When a model refuses a request for that reason, the gateway asks
once more without the temperature, or with reasoning off, and remembers it
for that model until the restart. So one app works with old and new models.

**Streaming.** With `stream: true` the answer has the streaming format, but
it is sent only after the whole answer has passed the output rules. Clients
that need the format work. The first words do not arrive earlier.

**Tools.** Set `tools = true` on a route to let models ask for tools:

```toml
[managed_gateway.routes.helpdesk]
teams = ["Support"]
targets = ["gpt-4o", "claude-sonnet-4"]
tools = true
```

`tools`, `tool_choice`, `tool_calls` and tool results then work across every
provider below, Bedrock included. The input rules look over tool results and
the output rules look over the arguments a model writes. A call for a tool
the request did not offer, or with arguments that are not JSON, is not passed
on. A route with tools cannot have a trial candidate. Your app still runs the
tools: put them behind [the agent gateway](agent-governance.md) to check and
record each run.

The response includes the selected model, token counts and
`x-agenticledger-attempts`. A 403 can mean a revoked key, a route outside
the team grant or a blocked response. Check **Security** and **Settings →
Audit**. If an answer is withheld, the caller gets a 403 and the ledger
records the completed provider call with usage and a placeholder.

## Add another provider

Register each model under `[managed_gateway.models."<model-id>"]`. Use
a distinct identifier per destination. Append its ID to the route's
`targets` list in fallback order. Set `key_env` to a dedicated variable
beginning with `AGENTICLEDGER_MODEL_SECRET_` where required.

| Provider setting | Connection |
| --- | --- |
| `openai` | OpenAI chat completions with a provider key |
| `anthropic` | [Anthropic compatibility API](https://platform.claude.com/docs/en/api/openai-sdk) with an Anthropic key |
| `gemini` | [Gemini compatibility API](https://ai.google.dev/gemini-api/docs/openai) with a Gemini key |
| `bedrock` | [Converse](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html) using the `bedrock` package extra, AWS region and credential chain. Omit `key_env`. The catalog probe uses ListFoundationModels. |
| `compatible` | Any other service that speaks OpenAI chat completions. Set `url` to its https address up to and including the version, such as `https://models.example.org/v1`. The probe reads `/models` |
| `local` | Set `port` for an OpenAI-compatible server at 127.0.0.1 on the worker. Its key is optional. |

Only connection establishment failures and HTTP 429, 502, 503, 504 or 529
trigger fallback. The failed model cools down on that route for 30 seconds.
An ambiguous timeout or malformed response ends the attempt without retry.
No provider receives client headers, cookies or virtual bearer credentials.
Review where every fallback can process data before enabling it.

## Policies and trials

- **Security** simulates the current text rules. Configure
  `managed_gateway.guardrails` in TOML or supply the whole section as JSON
  in `AGENTICLEDGER_MANAGED_GATEWAY`. Restart to change it. Use `deny_input`
  and `deny_output` for literal phrases. `sensitive` accepts `mask`, `block`
  or `allow`. Categories include email, SSN, IP, credit card and API key.
  Injection patterns are heuristic. They can miss attacks or block innocent
  text. Incident rows contain the team, direction and reason. Attribution
  headers and other metadata are outside these text checks.
- **Routing** uses `ordered`, `cost`, `latency` or `quality`. Cost uses
  approximate input size and the requested output limit. Latency ranks a
  moving average and samples unmeasured targets first. Quality ranks a
  smoothed pass fraction. A pass needs a complete response, policy clearance,
  the latency target and any configured required phrase. This measures
  those checks only. Compare task quality separately in Evaluations.
- **Trial** becomes available after a passing baseline when the registered
  candidate is cheaper on observed token counts. The first eligible request
  and then every Nth eligible request use the candidate. Eligibility requires
  the baseline to rank first. Only one sample may be outstanding. Failure
  rolls back the trial. Check a fresh passing baseline before retrying.
  The phrase check respects word boundaries, so “118 days” fails a check
  for “18 days”. A missing result expires on the next eligible call
  after 90 seconds. Completion and **Stop trial** both return to regular
  routing. A successful trial does not promote a model. Edit the configuration
  after reviewing evidence. In-flight work may still finish.
- **Savings** compare list prices for the same token volume. Projection
  uses average tokens from passing baseline replies times the sample target.
  Estimated net savings credit only accepted candidate answers at the baseline
  rate and subtract the cost of all priced candidate answers. A withheld reply
  incurs spend and earns no credit. Discounts, cache effects, retries and
  differences in answer length can change invoices.
  Counters are scoped to the managed configuration and reset when it changes.

These controls cover the managed endpoint. Keep provider credentials and
underlying tools inaccessible to callers. Restrict network ingress to the
intended paths. The [pass-through gateway](intelligent-gateway.md), replay
and agent endpoints have their own dispatch rules.

## Active-active deployment

Use separate standalone proxy processes against one writable PostgreSQL
primary. Supply identical configurations, prices, secrets and clock sync.
Configure `[managed_gateway]` with `active_active = true`, enable
`[governance]` with `shared_budgets = true`, set distinct admin, ingest and
`AGENTICLEDGER_AUDIT_HMAC_KEY` secrets, and use loop mode `warn` or `off`.
Use explicit session and run identifiers for cross-worker attribution.

Balance only `POST /ai/v1/chat/completions` across these workers. Check
`/readyz` before admitting traffic and disable automatic POST retries.
Keep management, background jobs, ordinary proxy traffic, replay and agent
operations on a single designated instance. Scope the network accordingly.
Database-backed keys, admission holds, rate windows, stop markers, cooldowns
and trial state coordinate managed requests across workers. Connection
probes, loop inference, live sockets and local caches remain worker-local.
Drain before changing configuration. The separate [tenant supervisor](tenant-clusters.md)
retains its single-leader behavior. See [release checks](production-readiness.md#managed-gateway-qualification)
before deploying.
