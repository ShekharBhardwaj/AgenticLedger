# Phase 13 production readiness review

Reviewed the application at `d03c7ea` and tested the fixes in this change.
The recommendation is a controlled staging rollout. A public multi-tenant
release still needs evidence from the intended infrastructure and providers.
This is a source review and local integration exercise by the implementing
team. It provides no independent security certification.

## Architecture and failure boundaries

```mermaid
flowchart TD
    Client[Agent or SDK] --> Gate[Ingest credentials and admission]
    Gate --> Route[Model route or eligible cache]
    Route --> Provider[Provider]
    Provider --> Capture[Normalize and apply capture policy]
    Route -->|Cache hit| Capture
    Capture -->|Call and usage transaction| Store[(Tenant database)]
    UI[Dashboard] --> Auth[Role and project checks]
    Auth --> Review[Evaluation and replay]
    Review -->|Dedicated replay credentials| Provider
    Auth --> Admin[Approvals, stops and statements]
    Admin --> Store
    Worker[Agent credential] --> Agent[Agent policy and audit]
    Agent --> MCP[Configured MCP or HTTPS backend]
    Agent --> Inbox[Encrypted inbox and leases]
    Inbox --> Store
    Store -->|Lock, checkpoints and state| Replica[Active and standby]
```

- **Live calls.** Admission checks run before provider dispatch. The
  capture and monthly count share a transaction. A provider can complete
  work before that transaction succeeds. Compare capture counters with
  ingress records before relying on totals. Provider cost and per-request
  billing measure different things.
- **Replay.** Evaluation uses pinned inputs and saved checks. A replay
  sends model inputs with dedicated credentials and does not execute
  suggested tools. Apply provider spend limits to those credentials.
  The demo and CI use simulated providers.
- **Management.** A project grant restricts an editor or administrator.
  Fleet operations need an unscoped role. A scoped editor can still act
  on a visible run. The dashboard can display a fleet stop to a reader
  without offering a control that the reader cannot use.
- **Agents.** Discovery, dispatch and queued delivery use separate agent
  credentials. An audit write precedes dispatch. A queue acknowledgment
  confirms receipt. Recipients must deduplicate business actions using
  the delivery ID because a lost acknowledgment can cause redelivery.
- **Availability.** The tenant process holds a PostgreSQL session lock.
  Standbys wait to acquire it before starting workers. One active replica
  handles the tenant's traffic. Size it for the full workload. Existing
  upstream operations may finish after leadership changes.

## Findings and corrective work

| Risk | Finding | Correction and evidence |
| --- | --- | --- |
| High | Several administrative actions checked the role alone. Resuming a run skipped the project check used when stopping it. | Require fleet access for global mutations and configuration. Validate visibility on resume. See `test_scope.py` and the read-only banner smoke test. |
| High | Forwarding metadata could change the local trust decision. Missing configured keys or files could silently select defaults. | Preserve the remote peer boundary. Reject unreadable configured secrets, missing explicit configuration and identical dashboard and ingest keys. See `test_remote_guard.py`, `test_readiness.py` and `test_config.py`. |
| High | Invalid privacy settings could widen stored content. Invalid retention could select unintended records. | Validate capture levels, redaction rules and retention before starting workers. See `test_redact.py` and `test_readiness.py`. |
| High | Blocking budget reads could fail open and unknown pricing could slip past a standalone run ceiling. | Refuse unverifiable spend with HTTP 503. Honor the configured pricing requirement for run ceilings. Preserve warning-only behavior. See `test_readiness.py`. |
| High | HTTP and LAN HTTPS each initialized the same application. The HTTPS listener also exposed relay routes. | Share one lifespan, drain both listeners and limit the TLS listener to dashboard routes and health checks. Exercise both real ports in `test_config.py`. |
| High | Capture tasks could outlive the store or race an erasure request. | Track stream settlement per application. Wait for already accepted work before deletion and shutdown, drain queued writes and settle budget holds. See `test_readiness.py` and `test_storage_recovery.py`. |
| High | Concurrent first startup could bind inconsistent accounts. Budget warnings excluded successful calls from billing. | Serialize account binding, validate tenant identity and meter completion independently of warnings. Test conflicting starts, stream errors and signed totals after takeover in `test_readiness.py` and `test_cluster.py`. |
| High | Queued operations could continue after a stop or revocation during audit. Competing claims could select the same row. | Recheck credentials and stop generation at dispatch. Lock and skip busy candidates in PostgreSQL. Verify encrypted delivery, stale leases, duplicate suppression and failover in `test_agents.py` and `test_cluster.py`. |
| Medium | Relay uploads and retained stream buffers had no byte limit. A stalled database ping could outlast the readiness probe. | Bound relay input and retained stream data. Mark oversized streams partial while preserving the client response. Time out store probes. See `test_readiness.py`. |
| Medium | Compose published on every interface and Uvicorn request logs included URL queries. | Default to loopback. Strip query strings from HTTP and WebSocket log records including the demo. Verify both Compose variants and the request log filter. |

## Local validation

| Check | Result |
| --- | --- |
| PostgreSQL 16 | 1,242 passed |
| SQLite with PostgreSQL migration coverage | 1,234 passed, eight PostgreSQL-only tests skipped |
| Python coverage on the SQLite run | 84.72% |
| Dashboard build and browser smoke suite | 60 passed |
| Original review regressions outside the repository | 15 passed |
| Ruff and both Compose configurations | Passed |

The full test run covers both storage backends, migrations, restart and
recovery, authenticated scope checks, routing, cache isolation, regression
decisions, audit integrity, queue behavior and tenant promotion. Browser
tests use isolated ledgers. The new failover test sends a model request,
queues an encrypted message, promotes a standby, retries the same send,
claims and acknowledges the original, sends another model request and
verifies the signed statement and audit chain.

The following measurements used `scripts/loadtest.py --calls 2000 --concurrency 32 --seed 10000`
with isolated SQLite and PostgreSQL 16 databases. The driver uses an
in-process ASGI client and a simulated upstream. Each run verified 2,001
captures including warmup with zero drops. Endpoint samples followed the
10,000-row seed. Other test suites ran on the same machine.

| Store | Calls/s | Median | P95 | Session list | 30-day report |
| --- | ---: | ---: | ---: | ---: | ---: |
| SQLite | 2,429.6 | 12.98 ms | 14.62 ms | 4.4 ms | 27.3 ms |
| PostgreSQL | 1,945.1 | 14.96 ms | 24.95 ms | 11.3 ms | 38.4 ms |

These are short local observations. They exclude provider latency, actual
ingress, sustained production traffic and multi-node contention.

## Release decision and rollback

1. Follow the [upgrade checks](deployment.md#upgrade-checks-for-existing-installations).
   Save the current image digest, configuration and key versions. Restore
   a backup into an isolated staging database and verify recorded pricing,
   a representative trace, saved evaluation and audit chain.
2. Deploy one test tenant with its own database and credentials. Verify
   exactly one Ready endpoint. Run the [backend access tests](commercial-platform.md#prevent-direct-access)
   from the intended workloads and test cross-tenant isolation. Check that
   ingress strips client-supplied forwarding headers and redacts queries in
   its own logs. Keep the dashboard and metrics private.
3. Run representative workloads through the intended provider, including
   canceled streams, quota failures, tool approvals, a replay and a
   controlled [failover](tenant-clusters.md#verify-a-handoff-in-staging).
   Measure recovery time, throughput, latency and memory against the
   deployment's service objectives. Set per-route upload and response
   limits and cap concurrency, including telemetry and buffered responses.
4. Check that operators receive alerts on zero or multiple active replicas,
   increasing capture drops, truncated streams, audit failures and stalled
   handoffs. Reconcile provider usage, successful relay requests and signed
   statements separately. Keep payment collection off until reconciliation
   and a payment integration are verified.
5. Halt rollout on any cross-tenant visibility, missing audit evidence,
   duplicate execution, unexplained usage difference or unmet service
   objective. Stop new traffic, drain work, preserve logs and inspect
   pending provider actions before retrying. Restore the prior image and
   configuration with the same key versions. Verify readiness, trace reads,
   queue state, audit integrity and a synthetic request before reopening
   traffic. Restore a backup only under the deployment's data recovery plan.

## Managed gateway qualification

Run the full SQLite and PostgreSQL suites in CI plus the dashboard smoke
suite. The repository tests cover synthetic provider failure, masking and
blocking, billed output refusals, expiry of a pending trial, competing
workers, fleet stops and queued task cancellation. Run the local benchmark
in an isolated environment with no live credentials.

```sh
python scripts/loadtest.py --managed --calls 1000 --concurrency 24 --seed 100000
```

The benchmark verifies capture counts and reports p50 and p95 latency.
Model replies are simulated. Database size, load and hardware change these
numbers. Treat these tests as local regression checks.

Before admitting production traffic, collect staging evidence for each gate.

| Gate | Evidence to record |
| --- | --- |
| Provider permissions | Small authorized calls with each intended model, usage reconciliation, a revoked key and a real catalog probe |
| Policy | Approved redaction cases, false-positive review, no raw blocked text in captures and no direct route to underlying services |
| Availability | Two independent hosts, one shared primary, load-balancer drain, restart during a pending trial, database interruption and recovery |
| Capacity | Sustained traffic at the intended mix, tail latency, connection pool saturation, missing captures and comparison with agreed service objectives |
| Recovery | Backup restoration, audit verification, credential rotation and trial stop with a documented owner |
| Interoperability | Named MCP and A2A client and server versions exercised with actual credentials and expected permission denials |

Use the [managed deployment instructions](managed-gateway.md#active-active-deployment).
Keep traffic in staging until the deployment owner accepts these results.
