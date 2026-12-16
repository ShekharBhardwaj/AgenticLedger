# Deploying Agentic Ledger

For a first local trace, follow the [quick start](../README.md#quick-start).
Choose one installation and keep its database location and configuration
consistent across restarts. Before sharing a proxy, review [runtime
hardening](#runtime-hardening).

## Installation and storage

| Launch method | Default SQLite database |
|---|---|
| `agenticledger start` | `~/.agenticledger/agenticledger.db` |
| `agenticledger serve` or `python -m agenticledger.proxy` | `agenticledger.db` in the working directory |
| Docker | `/data/agenticledger.db` in the mounted directory or volume |
| Compose | `./data/agenticledger.db` on the host |

An explicit `AGENTICLEDGER_DSN` overrides `db` in the TOML `[proxy]` section.
For an existing file, use an absolute DSN like `sqlite:////srv/ledger/agenticledger.db`.
Changing a path, volume or DSN selects a different database. It does not
copy the old history.

### Python and Postgres

With Python 3.10+ in an active virtual environment, install the driver
alongside the ledger. Set `DATABASE_URL` to the connection URI of an
existing database, such as `postgresql://user:password@db-host/agenticledger`.
The database user needs permission to create and update the ledger schema.

```bash
python -m pip install -U 'agentic-ledger[postgres]'
AGENTICLEDGER_DSN="${DATABASE_URL:?Set DATABASE_URL first}" AGENTICLEDGER_HOST=127.0.0.1 agenticledger start
```

For a fresh uv tool installation, replace the pip line with
`uv tool install 'agentic-ledger[postgres]'`. Use `[otel]` for OTLP protobuf
ingest or OpenTelemetry export, or `[postgres,otel]` for both extras.
The Docker image includes both.

### Docker Compose

Run these commands from the repository root. Compose builds the image as
[described below](#building-the-image-yourself) and publishes port 8000 on
all host interfaces. For a local-only install, change the port mapping to
`127.0.0.1:8000:8000` or use the [Docker run example](../README.md#other-install-options).

Docker networking can make the host appear remote. Set a private
`AGENTICLEDGER_API_KEY` before launching Compose and retain it when
recreating the container. Use it in the dashboard's **Dashboard access**
panel and the `x-agenticledger-api-key` header for protected API reads.
For a shared service, set a separate `AGENTICLEDGER_INGEST_KEY` and add
`x-agenticledger-ingest-key` to each client request and hook.

For an existing local container without configured authentication, retrieve
the generated dashboard pairing key privately with
`docker compose exec agenticledger cat /home/agenticledger/.agenticledger/pairing.key`.
It can change when you recreate the container.

For SQLite, use `docker compose up -d --build`. On Linux, prepare a new bind
mount first with `mkdir -p data && sudo chown 10001 data`. For a fresh
Docker-managed volume, use the following command and keep the same setting
in the Compose `.env` file for later runs.

```bash
AGENTICLEDGER_DATA_DIR=agenticledger-data docker compose up -d --build
```

For Postgres, the override adds a database, stores its data in `pgdata`
and sets the ledger DSN. Set a stable, URL-safe `POSTGRES_PASSWORD` before
the first launch and retain it for upgrades. The default is for local testing.

```bash
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d --build
```

The proxy routes OpenAI and Anthropic calls automatically. For a gateway,
set `AGENTICLEDGER_UPSTREAM_URL` in the Compose environment or pass
`-e AGENTICLEDGER_UPSTREAM_URL=https://openrouter.ai/api` to `docker run`.
Use a URL reachable from the container. Its loopback address reaches the
container itself.

### Back up and upgrade

1. Record the configuration and DSN. Check the current version at `/health`. Back up
   Postgres with `pg_dump`. For SQLite, stop the writer and back up the
   database directory, or run `sqlite3 "$HOME/.agenticledger/agenticledger.db" ".backup ledger-backup.db"`
   on the host for the default background service.
2. **Python** — Upgrade using the same installation method and database. For the
   [quick start](../README.md#quick-start) service, run
   `agenticledger stop` if still running, then `agenticledger upgrade` and
   `AGENTICLEDGER_HOST=127.0.0.1 agenticledger start`. Reapply any environment
   overrides, including the DSN, when you start it.
3. **Containers** — Pull the desired image and recreate the container with the
   same volume and environment. For Compose, rebuild with
   `docker compose build --pull --no-cache agenticledger` and run
   `docker compose up -d`, using the same `-f` files and volume settings
   for both commands. Avoid `down -v`, which deletes named volumes.
4. Check the running version and database connectivity, then open a known
   trace to confirm you are reading the original history.

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/readyz
```

---

## Test a restore before upgrading

Keep backups on restricted storage. For SQLite, use the online backup command
above, check the copy with `sqlite3 ledger-backup.db "PRAGMA integrity_check;"`
and point a separate proxy at the copy. For PostgreSQL, use a new empty
restore database with a separate DSN. The following example assumes the two
DSNs are configured locally.

```sh
pg_dump --format=custom --file=ledger.dump "$SOURCE_DSN"
pg_restore --exit-on-error --single-transaction --no-owner --dbname="$RESTORE_DSN" ledger.dump
```

Start the candidate against the restored copy with retention disabled.
Check a known call, its pricing evidence, project, replay and tool history.
Write a synthetic trace, restart and confirm both old and new records.
Reapply erasures made after the backup before serving restored data.

Readiness queries the calls table. During an outage, a proxy can still
forward requests and fail to record them. Monitor capture drops and reconcile
with the provider. A restart can lose pending asynchronous captures. Use
synchronous capture where that tradeoff is unacceptable.

## Getting the artifacts

| Channel | Name | Notes |
|---|---|---|
| PyPI | [`agentic-ledger`](https://pypi.org/project/agentic-ledger/) | Published via trusted publishing (OIDC, no long-lived tokens) with PEP 740 attestations. |
| GHCR | `ghcr.io/shekharbhardwaj/agentic-ledger` | Multi-arch (`linux/amd64`, `linux/arm64`), signed, with SBOM + provenance attestations. |
| Docker Hub | optional `docker.io` mirror (published only when the maintainer configures it) | When present, the same digest as GHCR; otherwise use the GHCR reference above as the canonical pull. |

**Enterprise mirrors (Artifactory, Nexus, AWS CodeArtifact, Azure
Artifacts):** no extra publishing step is needed. These products proxy the
public indexes - point a *remote repository* at PyPI for the package
(`pip install agentic-ledger` through your mirror URL) and a *remote Docker
repository* at GHCR or Docker Hub for the image. Your mirror caches and
scans the artifacts under your own policies.

## Verifying what you pull

Release images are signed with [Sigstore cosign](https://docs.sigstore.dev/)
(keyless - the signature is bound to the GitHub Actions release workflow
identity, not a key someone could lose):

```bash
cosign verify ghcr.io/shekharbhardwaj/agentic-ledger:latest \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp 'https://github\.com/ShekharBhardwaj/AgenticLedger/\.github/workflows/release\.yml@.*'
```

Each image also carries BuildKit **SBOM and SLSA provenance attestations**
(inspect with `docker buildx imagetools inspect <image> --format
'{{ json .SBOM }}'`), and every GitHub release attaches a standalone SPDX
SBOM (`sbom-agenticledger-image.spdx.json`) for ingestion into dependency
scanners.

Python packages on PyPI carry PEP 740 publish attestations - PyPI displays
the verified GitHub repository and workflow on the file details page.

## Building the image yourself

A plain checkout builds an image with the latest published package from PyPI.

```bash
docker build -t agenticledger .
```

To pin the PyPI package, add `--build-arg AGENTICLEDGER_VERSION=X.Y.Z`.
An `agentic_ledger-*.whl` in `dist/` takes precedence. To test a candidate,
place exactly one freshly built ledger wheel there and run
`docker build --build-arg REQUIRE_WHEEL=1 -t agenticledger:candidate .`.
This prevents a missing wheel from silently selecting a published package.

---

## Runtime hardening

### The container is non-root by default

The proxy runs as user `agenticledger` (uid 10001). Two consequences:

- **Named volumes** work out of the box - `/data` ownership is inherited on
  first mount.
- **Bind mounts on Linux hosts** need the directory handed over once:

  ```bash
  mkdir -p data && sudo chown 10001 data
  ```

  (Docker Desktop on macOS/Windows maps ownership automatically.)

For a read-only root filesystem, export your dashboard and ingest keys
before launching the container.

```bash
docker run --read-only --tmpfs /tmp \
  --cap-drop ALL --security-opt no-new-privileges \
  -v agenticledger-data:/data -p 127.0.0.1:8000:8000 \
  -e AGENTICLEDGER_API_KEY -e AGENTICLEDGER_INGEST_KEY \
  ghcr.io/shekharbhardwaj/agentic-ledger:latest
```

### TLS: terminate in front of the proxy

The agent-facing (ingest) port serves plain HTTP on purpose: SDK clients
verify certificates, and a self-signed cert would break them. For public
or production exposure, terminate TLS at a reverse proxy or your ingress,
like any other internal service. Keep the proxy bound to a private
interface and let only the terminator reach it.

For LAN convenience there is also an optional built-in, dashboard-only
HTTPS listener. Set `AGENTICLEDGER_TLS=1` (also accepts `true` or `auto`)
to serve the dashboard over HTTPS on `AGENTICLEDGER_TLS_PORT` (default
8443) alongside the plain-HTTP agent port. A self-signed certificate is
generated once under `~/.agenticledger/tls` and reused across restarts, so
a phone warns only once. It secures dashboard traffic on the LAN but is
not a substitute for a public CA.

Caddy (automatic certificates):

```text
ledger.internal.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

nginx:

```nginx
server {
    listen 443 ssl;
    server_name ledger.internal.example.com;
    ssl_certificate     /etc/ssl/ledger.crt;
    ssl_certificate_key /etc/ssl/ledger.key;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        # streaming responses (SSE) pass through untouched
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
```

`proxy_buffering off` matters: agents stream, and buffering breaks
token-by-token passthrough.

### Lock the doors

Every deployment that leaves localhost should set:

| Variable | What it closes |
|---|---|
| `AGENTICLEDGER_API_KEY` | Dashboard, read, and management endpoints require the admin key; scoped tokens can then be minted for narrower roles. |
| `AGENTICLEDGER_INGEST_KEY` | The proxy forwards traffic only when the caller presents the matching `x-agenticledger-ingest-key` header - closes the open-relay hole where anyone who can reach the proxy can spend your LLM credits. |
| `AGENTICLEDGER_HOST=127.0.0.1` | Bind a native process to loopback. In Docker, keep the container's default listener and publish with `-p 127.0.0.1:8000:8000`. |
| `AGENTICLEDGER_EXPORT_HMAC_KEY` | Compliance exports get a keyed tamper-evident integrity tag instead of a plain hash. |
| `AGENTICLEDGER_REPLAY_API_KEY` | Off by default. When set, `POST /api/replay` (editor role and above) can re-execute captured calls, spending real tokens on this key. Use a dedicated key with its own spend limit on your provider console, not your production agent key - replay spend then stays separately visible and separately capped. Agents' own keys are never stored, with or without this. |
| `AGENTICLEDGER_ALLOW_MODELS` / `AGENTICLEDGER_DENY_MODELS` / `AGENTICLEDGER_ALLOW_PROVIDERS` / `AGENTICLEDGER_DENY_PROVIDERS` | Which models and providers the fleet may call at all (globs, deny wins). A call outside the lists is refused with the rule named before any quota is spent; team cards can narrow the lists per team. |

Two controls are live state rather than settings. **Stop all calls**
(`POST /api/stop`, editor role) refuses every LLM call at the wall until
lifted with `DELETE /api/stop`; it is persisted in the store, so a rolling
restart cannot lift it quietly, and `agenticledger status` and `/health`
(`calls_stopped`) report it. Every refusal, whatever the wall, is recorded
as a `blocked:` row and counted in `/metrics` as
`agenticledger_refusals_total{reason="..."}`; alert on that counter the
way you would on 5xx rates.

### Protect the data you capture

Captured prompts are the most sensitive thing in this system. The controls,
in escalating order:

- `AGENTICLEDGER_REDACT=all` (or a list: `email,ssn,credit_card,ip,api_key`) - 
  scrub PII/secrets before they are stored; `AGENTICLEDGER_REDACT_PATTERNS`
  adds your own regexes.
- `AGENTICLEDGER_CAPTURE_LEVEL=metadata` - store only metrics and metadata
  (model, tokens, cost, latency, agent, status), never prompt/response
  bodies.
- `AGENTICLEDGER_RETENTION_DAYS=30` - a background worker purges older calls.
- `AGENTICLEDGER_AUDIT_LOG` is on by default - who viewed, exported, or
  deleted what.

---

## Scaling: the honest section

Run **one replica**. Budget enforcement, rate limiting, and the loop
engine's thread/run tracking keep working state in process memory - two
replicas behind a load balancer would each see half the traffic and enforce
half the truth. What that costs you in practice is small: the proxy is an
async passthrough, and a single instance comfortably handles the request
rates agent fleets generate (LLM calls are seconds-long; the proxy's added
work is milliseconds). Scale vertically first; shared state for
multi-replica deployments (Redis) is on the roadmap. The 0.9 kill
switch follows the same stance: a stop takes effect instantly on the
replica that receives it and persists in the database, but other
replicas only load stop markers at startup, so with multiple replicas a
stopped run is fully blocked only after they restart.

What you *can* do today:

- Point many machines' agents at one central proxy (that is the intended
  shared-service shape).
- Use Postgres so dashboards, the MCP server (`agenticledger mcp`), and API
  consumers read the ledger without touching the proxy's write path.
- Watch `/metrics` (Prometheus format) and probe `/health` and `/readyz` - 
  the container image ships a `HEALTHCHECK` that hits `/health`.

## Compliance paperwork

The documents a review asks for, ready to attach, are in
[docs/compliance](compliance/README.md): the data-flow diagram, the
data-processing description and DPA annex, the subprocessor statement,
the HIPAA posture, the SOC 2 and ISO 27001 control mapping, and the
support window.

## Deployment checklist

- [ ] Image pulled by digest or verified with `cosign verify`
- [ ] `AGENTICLEDGER_API_KEY` and `AGENTICLEDGER_INGEST_KEY` set
- [ ] TLS terminated in front for public exposure (or `AGENTICLEDGER_TLS=1` for the built-in dashboard-only listener on a LAN); proxy not reachable directly
- [ ] Redaction/capture level/retention chosen deliberately
- [ ] Postgres DSN for shared deployments; backups scheduled
- [ ] `/metrics` scraped; `/health` wired to your orchestrator's probes
- [ ] Single replica (see above), sized with headroom
