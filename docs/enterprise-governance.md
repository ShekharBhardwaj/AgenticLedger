# Enterprise governance

A support agent wants to explain a refund. You can require an administrator
to review its model request before it reaches a provider. A grant permits
one matching retry. It cannot issue a refund, raise a budget or override
a denial.

This page covers model requests. For which agent may call which tool, see
[agent governance](agent-governance.md).

## Try a simulated request

Start the local demo with `python scripts/replay_demo.py --port 8097`.
The demo uses simulated models and a temporary ledger. In a second shell,
define this helper and send the first request.

```sh
refund() {
  curl -si http://127.0.0.1:8097/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -H 'x-agenticledger-agent-name: refund-review' \
    -H 'x-agenticledger-session-id: approval-demo' "$@" \
    -d '{"model":"demo-original","messages":[{"role":"user","content":"My receipt for order 7332 shows $89 plus $6 shipping. How much was refunded?"},{"role":"assistant","content":"Shipping is nonrefundable."}]}'
}
refund
```

1. Expect HTTP 403 with `approval_required`. Copy the value of the
   `x-agenticledger-approval-id` response header.
2. Open [Settings → Governance](http://127.0.0.1:8097/app#/settings/governance).
   Click **Refresh governance** if needed. Match the request ID and review
   the rule, team, model choices, tool access and estimated cost. Verify the
   business context with the caller. The queue omits message content.
3. Enter a short reason such as “Verified order 7332 against the receipt”
   and choose **Approve once**. Nothing is sent automatically.
4. In the same shell, replace `ID` with the copied value and run
   `refund -H 'x-agenticledger-approval-id: ID'`. Expect an $89 answer.
   Repeat that command and expect HTTP 403 with `approval_invalid`.
5. Refresh the panel. Check **Recent decisions** for the used grant.
   Open **Audit report**, choose **Last 24 hours**, then **Generate report**
   and **Download JSON**. Look for the request, decision and use events.

## Configure a deployment

Rules and shared budgets default to off. Configure dashboard authentication
and restrict ingest access before enabling them. In open local mode anyone
with dashboard access can approve. Use named administrators for accountability.
Keep the same configuration, pricing, audit key, ledger database and synchronized
clocks across workers. Merge these sections into the existing TOML and restart.

```toml
[budgets]
daily = 100.0
action = "block"

[governance]
shared_budgets = true
approval_minutes = 15

[[governance.rules]]
name = "Review production tool calls"
effect = "approve"
environment = "prod*"
tools = true

[[governance.rules]]
name = "Block experimental models for support"
effect = "deny"
team = "support"
model = "experimental-*"
```

`AGENTICLEDGER_GOVERNANCE` accepts the governance table as JSON and
overrides the entire table. Governance requires audit logging. Shared
budgets require `block` or `both`. Invalid settings stop startup.

### How rules match

Each of up to 128 rules needs a unique name and an effect. All filters
within a rule must match. A matching `deny` takes precedence. Any number
of matching `approve` rules require one approval. A rule with no filters
applies to every eligible request.

- `model`, `provider`, `team`, `agent_name`, `app_id`, `user_id` and
  `environment` accept case-insensitive shell patterns. Model checks include
  the requested name, every weighted target and every fallback.
- Team comes from the ingest card. Treat other caller-supplied labels as
  untrusted unless a trusted ingress sets them and strips incoming copies.
  The environment defaults to `development`. Missing fields match as empty strings.
- `tools = true` matches requests that supply tool definitions.
  This controls model dispatch, before any tool selection or execution.
- `min_estimate_usd` matches at or above a nonnegative threshold.
  The most expensive possible model determines this estimate. Unknown
  prices also match the threshold.

These controls apply to live LLM proxy calls. Token counting, replay,
embedding and judge jobs have separate paths. A refusal still follows
the ledger's capture and redaction settings. Choose metadata-only capture
when prompts must stay out of the ledger.

### What a grant covers

The caller must repeat the request with the returned approval header.
Keep the path, query, JSON body, caller credentials, attribution and request
headers consistent. The fingerprint also binds the matched rules, routing
pool and estimate. A weighted route may choose another model in that pool.
The proxy strips the approval header before forwarding.

Approval expires 1–1440 minutes from creation (default 15). A rejection,
expiry, mismatch or second use returns 403. The grant is consumed before
dispatch, even if the provider later fails. Approval transitions and their
audit entries commit together. A failed write returns 503. Conflicting or
expired review decisions return 409.

### What the budget measures

For each applicable cap the database checks successful recorded spend,
outstanding estimates and the incoming estimate together. Session and run
caps cover retained history. Global, team, agent and user daily caps reset
at UTC midnight. A missing price or insufficient room blocks admission at
the configured budget status (normally 429). Unavailable shared admission
returns 503. Local blocking budgets and run ceilings also return 503 when
the spend read fails. Warning-only local budgets allow dispatch and record
a warning. A run ceiling alone honors `AGENTICLEDGER_BUDGET_UNPRICED=refuse`.
Local budgets can admit the request that crosses the cap. Shared budgets
include the incoming estimate before dispatch.

Workers renew holds every five minutes. A committed capture supersedes
the hold. An abandoned hold expires after 15 minutes without renewal.
Estimates can differ from provider charges, and missing or purged captures
cannot contribute to recorded spend. Monitor capture drops and reconcile
against provider invoices. Use [tenant mode](tenant-clusters.md) for a
standby that recovers rate limits, loop checkpoints and stop markers.
Independent standalone workers keep their own live state. See the
[deployment guidance](deployment.md) for scaling.

## Administrator API

These endpoints require a fleet administrator without a project scope.

| Method | Path | Result |
| --- | --- | --- |
| GET | `/api/governance` | Rules, shared daily totals if configured, and up to 500 unexpired requests, pending first |
| POST | `/api/governance/approvals/{id}` | Send `{"decision":"approved","reason":"Verified receipt"}` or use `rejected`. Supply 1–300 printable characters and omit secrets. |
| GET | `/api/governance/report?days=7` | Event counts grouped by action and actor role over the previous 1–90 days |
| GET | `/api/audit` | Individual audit entries, filterable by approval ID using `target` |
| GET | `/api/audit/verify` | Verify the audit chain |

The queue drops expired entries. The audit log retains the decision history.
Generating a report records an event after the reporting window closes.
