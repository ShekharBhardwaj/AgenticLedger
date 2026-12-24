# Tenant isolation and failover

Use tenant mode when separate customers need independent ledgers or a
standby must take over after a proxy failure. Each tenant has its own
database, login, audit key, authentication secrets, service address
and pair of proxy processes. Size the active proxy for the entire tenant.
Extra replicas provide redundancy only.

| Example tenant | Kubernetes namespace | PostgreSQL database | Internal service |
| --- | --- | --- | --- |
| `north` | `ledger-north` | `agenticledger_north` | `agenticledger.ledger-north.svc:8000` |
| `south-west` | `ledger-south-west` | `agenticledger_south_west` | `agenticledger.ledger-south-west.svc:8000` |

The deployment selects the tenant before the proxy starts. A client cannot
select another database using a header, project label, path or token.
Tenant names start with a lowercase letter and accept lowercase letters,
digits and internal hyphens, up to 40 characters. The proxy checks both
the DSN and the database it actually reaches. Use a dedicated PostgreSQL
role per tenant and restrict its connection and schema privileges to that
database. The role needs to create and migrate its ledger tables.

## Run a pair

1. Provision a backed-up PostgreSQL database with a single writable primary.
   Point both replicas at the same primary endpoint with TLS and certificate
   verification. Use a direct connection or a session pool. Transaction
   pooling breaks the lifetime of the election lock. Allow one election
   session per process and up to ten additional pooled connections for the
   active process, plus headroom during replacement.
2. Install the same build of `agentic-ledger[postgres]` on both hosts.
   Supply the settings below through the deployment's secret manager.
   Use identical settings within a tenant and unique secrets across tenants.
3. Run `python -m agenticledger.proxy` on each host with
   `AGENTICLEDGER_HOST=0.0.0.0` (or the host's private address): a ledger
   listens on this machine only by default, and the ingress could not
   reach it. Check each host's
   `GET /health` for its role. Route normal traffic and WebSockets only
   to the host answering HTTP 200 at `GET /readyz`. Terminate TLS at the
   private ingress. Restrict access to both hosts and use distinct tenant
   origins, including for dashboard sign-in.

| Setting | Value for the first example |
| --- | --- |
| `AGENTICLEDGER_TENANT` or `proxy.tenant` | `north` |
| `AGENTICLEDGER_HOST` or `proxy.host` | `0.0.0.0`, or the private address the ingress connects to |
| `AGENTICLEDGER_DSN` | PostgreSQL URI ending in `/agenticledger_north` before connection options |
| `AGENTICLEDGER_API_KEY` | Dedicated administrator key |
| `AGENTICLEDGER_INGEST_KEY` | Separate key for agents |
| `AGENTICLEDGER_AUDIT_HMAC_KEY` | Stable, separate key for the tenant audit chain |

Tenant mode enables shared budget enforcement and strict auditing. Configure
actual limits and policies as described under [governance](enterprise-governance.md).
Synchronous capture, audit logging and blocking budget actions are required.
Configure both replicas through the deployment. Dashboard writes to the
local configuration and in-place restarts return 409. Existing standalone
deployments keep their current defaults when the tenant setting is absent.

For migration, stop all standalone writers first. Back up the ledger,
restore it to the dedicated database and retain the original audit key.
Verify its audit chain before opening traffic. A previously unkeyed audit
chain needs separate migration planning. Never mix independent proxies and
tenant replicas against the same database.

## Kubernetes

Render a Kubernetes List locally. Use a verified image digest from a build
that includes tenant mode. A cold Docker build can pull a published release
which predates this feature. Use the project's candidate wheel build when
testing unreleased code.

```sh
python -m agenticledger.proxy.kubernetes --tenant north \
  --image "${LEDGER_IMAGE:?set the repository and sha256 digest}" > north.json
```

The list includes a restricted namespace, ingress NetworkPolicy, internal
Service, PodDisruptionBudget and two-pod ReplicaSet. It contains no secret
values. Provision the namespace and its credentials through the platform's
secret manager before starting the pods. Supply a Secret named
`ledger-credentials` in `ledger-north` with the four keys `DSN`, `API_KEY`,
`INGEST_KEY` and `AUDIT_HMAC_KEY`. An optional `ledger-settings` ConfigMap
accepts nonsecret environment variables such as `AGENTICLEDGER_RATE_LIMIT_RPM`
and `AGENTICLEDGER_BUDGET_DAILY`.

```sh
kubectl apply --dry-run=server -f north.json
kubectl apply -f north.json
kubectl -n ledger-north get pods -l app.kubernetes.io/name=agenticledger -o wide
kubectl -n ledger-north get endpointslices -l kubernetes.io/service-name=agenticledger
```

Expect **one Ready pod and one running standby**. The headroom for voluntary
disruption is deliberately small. Prefer separate nodes and verify placement.
A standby responds to liveness probes but returns 503 for readiness, API calls
and proxy requests. Its WebSockets close with 1013. The Service excludes it.
Use a network plugin enforcing NetworkPolicy. Default ingress is limited to
pods in that namespace. Place a trusted ingress there or grant the intended
ingress controller access explicitly. Restrict egress and namespace access
according to the deployment. No public ingress or database is created.

A ReplicaSet replaces missing pods without requiring both pods to be Ready.
Applying a changed template leaves existing pods running. For an upgrade,
back up first, apply the new template and replace the **standby**. Confirm
it starts and connects to the same primary. Drain the active pod before
replacing it. Verify promotion and a new standby before proceeding with
another tenant. Roll back with the previous compatible image and settings
using the same sequence. Keep the previous database backup available.

## What carries over

A PostgreSQL session advisory lock elects one active proxy per database.
The standby polls once a second. The owner checks leadership on admission,
database checkout and outbound model requests. Loss of ownership invalidates
that term, closes the old app and cancels its remaining requests. Promotion
creates a fresh app and loads durable state before publishing readiness.

| State | On takeover |
| --- | --- |
| Fleet and run stops, budgets, approvals, audit, traces and saved evaluations | Read from PostgreSQL |
| Global, session, agent and user rate limits | Keep their sliding 60-second windows, using database time and hashed keys |
| Loop protection | Recover the latest 10,000 session checkpoints, including message digests, run identity, step counts, repeat streaks and blocks |
| Pending tool pairings, gateway rotation, semantic cache, live connections and unfinished replay tasks | Process-local. Reconnect and review unfinished work before retrying |

The ledger writes a checkpoint in the same transaction as its captured
call. Deleting its backing call also deletes the checkpoint. Pending tool
arguments and prompt text stay out of checkpoints. Normal ledger retention
and capture settings still apply to trace records. An abandoned budget hold
expires after 15 minutes. Reconcile ambiguous in-flight calls with the
provider before retrying. A provider might already have accepted a request
whose response was lost.

## Verify a handoff in staging

Send a tagged test call to a simulated upstream. Engage the run stop and
confirm that the next call is blocked. Terminate the active test process.
Check that the standby becomes Ready, that the same run remains blocked and
that `GET /api/audit/verify` succeeds with administrator credentials.
Check another tenant independently. On a database outage, expect no Ready
replicas until a writable primary becomes reachable and one replica obtains
the lock. Alert on zero or multiple Ready endpoints, missing standby pods,
dropped captures and audit failures.

Failover time includes PostgreSQL detecting a dead session, application
startup, readiness probes and endpoint propagation. Test network loss and
database failover in the target environment. The proxy relies on the
database service to prevent two writable primaries.
