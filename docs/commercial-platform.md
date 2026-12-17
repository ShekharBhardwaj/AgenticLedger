# Managed tenants and usage statements

Use one [tenant cluster](tenant-clusters.md) per customer. An operator
renders the desired fleet locally and manages each tenant through its
own Settings page. There is no shared administrator key or public signup
endpoint. The operator supplies the Kubernetes cluster, PostgreSQL,
backups, secrets and private TLS routing.

## Provision a tenant

1. Prepare each database, database login and namespace as described in
   [Tenant isolation and failover](tenant-clusters.md). Restrict writes to
   workload labels, policies and secrets to trusted operators. Use a
   dedicated namespace even for a trial.
2. Set up the four standard keys in the namespace's `ledger-credentials`
   Secret. Add a unique random `BILLING_KEY` of at least 32 bytes for a
   tenant with billing. Add `HANDOFF_KEY` for a tenant with queues.
   The optional `ledger-agent-secrets` Secret should contain only
   destination credentials named `AGENTICLEDGER_AGENT_SECRET_*`.
   The optional `ledger-settings` ConfigMap holds nonsecret settings
   such as `AGENTICLEDGER_AGENTS`. Set the receiving agent's
   [inbox mode](agent-governance.md#queue-handoffs-for-an-offline-recipient)
   there. The fleet's `queue` flag wires the encryption key into the pods.
3. Save the example as `fleet.json`. Replace the illustrative image with
   your verified build and set your own prices. Omitting billing leaves
   metering off with the default configuration.

```json
{
  "image": "registry.example.org/ledger@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "tenants": [
    {"id": "north", "queue": true, "billing": {
      "plan": "trial", "base_cents": 0, "included": 1000, "per_thousand_cents": 100
    }},
    {"id": "south"}
  ]
}
```

4. Render, review and validate before applying to the intended cluster.
   The renderer requires a digest and rejects duplicate tenants. It has
   no cluster credentials or side effects.

```sh
python -m agenticledger.proxy.managed --fleet fleet.json > tenants.json
kubectl apply --dry-run=server -f tenants.json
kubectl apply -f tenants.json
kubectl -n ledger-north get pods,svc,networkpolicy
```

5. Verify exactly one ready gateway per tenant. Apply the access tests
   below before opening traffic. Sign in with an unscoped administrator
   and open **Settings → Overview → Deployment and usage**. Expand **Setup checklist**
   to check authentication, audit signing and shared budgets. Send a
   model request through that tenant and refresh to check capture.
   The checklist detects stored successes, so retention can clear that
   indicator. Confirm the other tenant cannot read the request.
6. Use the [tenant rollout procedure](tenant-clusters.md) for configuration
   and image changes. A ReplicaSet template update alone leaves existing
   pods running. Removing a tenant from the file leaves deployed resources
   in place. For offboarding, close ingress, revoke credentials, drain
   handoffs, reconcile usage and apply the agreed data retention policy.

## Prevent direct access

The generated `gateway-only` policy selects **backend pods** labeled
`agenticledger.io/backend: "true"` in each managed namespace. It admits
TCP 443 and 8443 from that namespace's gateway pods. Use those destination
pod ports or adjust the policy before applying. Keep backend services
private and require a gateway-only credential on every tool and inbox.
Rotate any backend credentials previously given to agents. For external
backends, enforce equivalent private access and gateway identity at the
destination firewall, API service or mTLS proxy.

Use a network plugin that enforces [Kubernetes NetworkPolicy](https://kubernetes.io/docs/concepts/services-networking/network-policies/).
Review all other policies selecting the pods because their allows combine.
Keep untrusted clients out of privileged or host-network pods and deny
them the ability to impersonate gateway labels, read secrets, port-forward
or exec into trusted workloads. Remove alternate public routes. Network
policy alone cannot control actions an agent can run locally.

Before launch and after every change, verify the following in staging.

| Test | Expected result |
| --- | --- |
| Normal agent pod connects directly to a labeled backend service or pod IP | Connection blocked |
| Another tenant's gateway connects to the backend | Connection blocked |
| Authorized network client omits the gateway credential | Backend rejects authentication |
| Support calls lookup through the gateway | Result and audit event |
| Support requests refund through the gateway | Denial and no backend call |

## Usage accounting

Standalone deployments can set a top-level `[billing]` TOML table or
`AGENTICLEDGER_BILLING` JSON with the four example fields and an
`account` slug. The fleet renderer uses the tenant ID for this slug.
Protect both dashboard and ingest, enable auditing and supply a separate
`AGENTICLEDGER_BILLING_KEY` or `AGENTICLEDGER_BILLING_KEY_FILE`.
Keep all replicas on the same plan and key. The first account binding is serialized across workers. Each database
belongs to one billing account. In tenant mode that account must equal
the tenant ID. Disabling billing stops counting and hides the exports.

The first startup, administration read or successful capture in a UTC
month snapshots the plan for that month. A month with no such activity
has no statement. A plan change takes effect at the next snapshot. The
counter increments in the capture transaction for HTTP 200 model requests
that complete, excluding token counts, interrupted streams and stream
errors. A budget warning on a successful response still counts. It uses
persistence time. Failed or dropped captures, imports, MCP operations and handoffs
do not increment it. Monitor capture drops and reconcile with ingress
logs before invoicing. Trace deletion leaves aggregate totals intact.

Prices are integer USD cents. Each month adds the base fee to the excess
request count times the per-thousand rate divided by 1,000, rounded once
to the nearest cent with halves rounded up. For the example plan, 1,250
successful captures cost $0.25. Provider inference spend is separate.

Fleet administrators can read `GET /api/platform` and download an audited
`GET /api/platform/statements/YYYY-MM` from Settings. The current month
is provisional. Verify a saved file in a trusted environment with the
signing key supplied in `AGENTICLEDGER_BILLING_KEY`.

```sh
python -m agenticledger.proxy.managed --verify-statement usage-2026-04.json
```

The HMAC covers the sorted compact JSON document and a version prefix.
Keep the key used at export for verification. Anyone with that key can
sign documents. Check the account, period and provisional flag before
importing, and deduplicate by account and period. Statements do not
collect payments, calculate tax or create invoices with a payment provider.
