# Deploying Agentic Ledger

For a first local trace, follow the [quick start](../README.md#quick-start).
Choose one installation and keep its database location and configuration
consistent across restarts. Before sharing a proxy, review [runtime
hardening](#runtime-hardening).

See the [production readiness review](production-readiness.md) for deployment
checks and expected behavior during outages.

After startup, open **Settings → Overview → Setup checklist** with fleet
admin access. Use **Settings → Configuration** to confirm the active proxy
settings and their sources. The [dashboard guide](dashboard.md#manage-the-ledger)
links to each administration section.

## Upgrade checks for existing installations

- Confirm the explicit `AGENTICLEDGER_CONFIG` path and every configured
  secret file exist and are readable. Missing paths stop startup. Supply
  different dashboard and ingest keys. Test startup with the service account.
- Check capture levels, redaction categories and custom regexes. Invalid
  settings stop startup. Negative retention is refused. Zero days means
  purge immediately, so leave retention unset to keep history.
- Review project assignments. People management, configuration, gateway
  settings, repricing and pairing require fleet administrators. Fleet stops,
  redetection and test notifications require an unscoped editor or admin.
  Project editors can still stop and resume their own visible runs.
- Set `AGENTICLEDGER_RELAY_MAX_BYTES` or `[proxy] relay_max_bytes` if the
  default 33,554,432 bytes (32 MiB) is too small. The relay rejects larger
  request bodies with HTTP 413. Streaming replies continue to the client
  when the capture exceeds this limit. The stored record is partial and
  unpriced, and usage billing excludes it. When a budget or run ceiling
  applies, such a call counts for its full reservation as an estimate
  (see [pricing](pricing.md#when-no-usage-comes-back)). Alert on increases in
  `agenticledger_capture_truncated_total` and capture drops. Configure
  separate body, response, concurrency and timeout limits at ingress and
  upstream. This limit covers the relay request and retained stream buffer.
- The readiness store probe times out after two seconds. Check capacity
  and pool saturation if it returns 503. Use `/health` for liveness.

## Installation and storage

| Launch method | Default SQLite database |
|---|---|
| `agenticledger start` | `~/.agenticledger/agenticledger.db` |
| `agenticledger serve`, `python -m agenticledger.proxy` or `agenticledger mcp` | `~/.agenticledger/agenticledger.db` |
| Docker | `/data/agenticledger.db` in the mounted directory or volume |
| Compose | `./data/agenticledger.db` on the host |

#### Which database is used

The ledger picks the database in this order:

1. `AGENTICLEDGER_DSN` set in the shell. A relative SQLite path there starts
   from the folder you run the command in.
2. `db` in the `[proxy]` section of the active config file. Run
   `agenticledger config path` to see which file that is:
   `AGENTICLEDGER_CONFIG` comes first, then `./agenticledger.toml` in the
   folder you run from, then `~/.agenticledger/config.toml`.
3. `db` in `~/.agenticledger/config.toml`, when the active file is a project
   file that sets none. Every other setting still comes from the project
   file. This keeps a project file that only sets an upstream writing to your
   usual ledger. Set `db` in the project file to give that project its own
   database.
4. The default in the table above.

A named instance (`agenticledger start --name demo`) keeps its own database
and ignores `db` in the config file. `agenticledger mcp` follows the same
rules, and `agenticledger mcp --name demo` opens a named instance's database.
`agenticledger start` prints the database it opened.

#### Relative paths and existing databases

A relative SQLite path in a config file starts from that file's folder.
Older versions started it from the folder the ledger was launched in, so the
ledger does not leave an existing database behind:

- If a database with that relative name already exists in the folder you
  start from, it stays in use. One note says so and prints the
  `agenticledger config set proxy.db sqlite:///<absolute path>` command that
  makes the choice permanent. This applies to the active config file. A `db`
  borrowed from `~/.agenticledger/config.toml` by a project folder starts
  from `~/.agenticledger/`.
- `agenticledger start` remembers the file it settled on in
  `~/.agenticledger/proxy.database`. After that, `mcp`, `serve` and a later
  `start` from any folder open the same file, until you pin the path or
  change the setting.
- Before the first `agenticledger start` on the new version, a command run
  from a different folder (for example an MCP client launching
  `agenticledger mcp`) opens the file beside the config file. Run
  `agenticledger start` from your usual folder once, or pin the path.
- If that first `agenticledger start` runs from a different folder, it
  settles on the file beside the config file, and later commands follow it.
  A command run in your usual folder then says that the database there is
  not in use and prints the command that switches to it.

With no database configured anywhere, `serve` and `mcp` keep using an
`agenticledger.db` in the current folder while
`~/.agenticledger/agenticledger.db` does not exist or holds no records (a
command that only reads, such as `mcp`, can create it empty). When both hold
records they use the home one and say that the local file is not in use. If the home folder
cannot be used at all, they use `agenticledger.db` in the current folder and
say so.

To avoid any doubt, use an absolute DSN like
`sqlite:////srv/ledger/agenticledger.db`. Changing a path, volume or DSN
selects a different database. It does not copy the old history.

### Python and Postgres

With Python 3.10+ in an active virtual environment, install the driver
alongside the ledger. Set `DATABASE_URL` to the connection URI of an
existing database, such as `postgresql://user:password@db-host/agenticledger`.
The database user needs permission to create and update the ledger schema.

```bash
python -m pip install -U 'agentic-ledger[postgres]'
AGENTICLEDGER_DSN="${DATABASE_URL:?Set DATABASE_URL first}" agenticledger start
```

For a fresh uv tool installation, replace the pip line with
`uv tool install 'agentic-ledger[postgres]'`. Use `[otel]` for OTLP protobuf
ingest or OpenTelemetry export, or `[postgres,otel]` for both extras.
Use `[policy]` for agent gateway rules kept in a policy file.
The Docker image includes all three.

### Docker Compose

Run these commands from the repository root. Compose builds the image as
[described below](#building-the-image-yourself) and publishes port 8000 on
`127.0.0.1` by default. **Before upgrading a shared installation**, set
`AGENTICLEDGER_PUBLISH_ADDRESS` to the intended private host interface in
the Compose environment. Leave it unset for a local install. Configure
authentication and restrict access before accepting remote clients.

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
   Postgres with `pg_dump`. For SQLite, run `agenticledger backup`, also
   while the ledger is running.
2. **Python**: Upgrade using the same installation method and database. For the
   [quick start](../README.md#quick-start) service, run
   `agenticledger stop` if still running, then `agenticledger upgrade` and
   `agenticledger start`. Reapply any environment
   overrides, including the DSN, when you start it.
3. **Containers**: Pull the desired image and recreate the container with the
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

Keep backups on restricted storage. They hold everything the ledger recorded.
Your settings file and keys are not in them, so keep those separately,
including `AGENTICLEDGER_AUDIT_HMAC_KEY` if you set one.

**SQLite**

```sh
agenticledger backup ledger.backup
agenticledger backup --check ledger.backup
agenticledger restore ledger.backup --to trial.db
```

`backup` copies one moment of the database, restores the copy to a temporary
folder, compares every table row by row, opens it as a ledger and walks the
audit trail. It says it is done only after that. `--check` repeats the proof
later and changes nothing. It needs free space for about two more copies.

To put a backup in place, stop the ledger and run
`agenticledger restore ledger.backup --replace`. The present database is kept
beside it. People removed, keys ended, and users or sessions erased since the
backup stay that way, and open invites end. On a new machine there is no present database to read
that from, so the command reminds you to do it by hand.

In a container, run `backup` with `docker compose exec` and write to a mounted
folder. For `restore`, stop the service and use `docker compose run --rm`.
The command cannot see a ledger that runs in another container.

**PostgreSQL**: use a new empty restore database with a separate DSN. The
following example assumes the two DSNs are configured locally.

```sh
pg_dump --format=custom --file=ledger.dump "$SOURCE_DSN"
pg_restore --exit-on-error --single-transaction --no-owner --dbname="$RESTORE_DSN" ledger.dump
```

Start the candidate against the restored copy with retention disabled.
Check a known call, its pricing evidence, project, replay and tool history.
Write a synthetic trace, restart and confirm both old and new records.
For PostgreSQL, reapply erasures, removals and ended keys made after the
backup before serving restored data.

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

Both local listeners share the same store, capture queue and background
workers. The optional LAN listener serves dashboard paths, authenticated
management APIs and health checks. It refuses model relay, telemetry ingest
and agent execution. The primary HTTP port still serves the full application.

#### Where the ledger listens

A native ledger (`agenticledger start`, `agenticledger serve`,
`python -m agenticledger.proxy`) listens on `127.0.0.1` unless you say
otherwise. Only programs on the same machine can connect. On Docker Desktop
for Mac, containers count as programs on the same machine: a container
reaches the ledger at `host.docker.internal` and its connection arrives
from `127.0.0.1`. Treat containers there as local programs, and set
`AGENTICLEDGER_API_KEY` if you run containers you do not trust. (Docker
Desktop for Windows was not tested.) Earlier versions
listened on every network interface, so after an upgrade agents on another
machine, containers that reach the host over the network, and a phone on the
same wifi get "connection refused" until you open the ledger again:

```bash
agenticledger config set proxy.host 0.0.0.0
agenticledger stop && agenticledger start
```

The same change can be made with no terminal: open the dashboard, go to
Settings, Configuration, change **listening on** and press **Restart now**.
The page offers `127.0.0.1` and `0.0.0.0`. A ledger started with
`AGENTICLEDGER_HOST` in its environment keeps that value, and the page says
so.

`AGENTICLEDGER_HOST=0.0.0.0` does the same for one launch. The startup line
and `agenticledger start` both say where the ledger is listening. The Docker
image is unchanged: it listens on every interface inside the container, and
you choose the exposure when you publish the port.

Once other machines can connect:

- The dashboard and its APIs ask every other machine for a key. With no
  `AGENTICLEDGER_API_KEY` set, that is the pairing key the ledger generated
  for itself (see [Pairing another device](#pairing-another-device)).
- The model relay and the hook and telemetry endpoints stay open to anyone
  who can connect until you set `AGENTICLEDGER_INGEST_KEY`. Set it before
  you open the ledger on a network you do not fully trust.

#### Who counts as the local machine

With no API key set, the dashboard is open to a caller on the ledger's own
machine. A caller counts as local only when all three hold: the connection
comes from this machine, no forwarding header (`X-Forwarded-For`,
`X-Real-IP`, `CF-Connecting-IP`, `Forwarded`, `X-Forwarded-Host`) says the
real caller is elsewhere, and the request's `Host` names this machine as
`localhost`, a name ending in `.localhost`, `127.0.0.1` (or any `127.x`
address) or `[::1]`. `curl`, SDKs, hooks and MCP clients pointed at
`http://localhost:8000` or `http://127.0.0.1:8000` are local. Everything
else needs the key. That includes a web page that points its own name at
`127.0.0.1`, a browser opened at `http://0.0.0.0:8000`, and a visitor
relayed by a reverse proxy on the same machine when that proxy passes
`Host` through or adds a forwarding header.

This rule has one gap you must close yourself. A reverse proxy on the same
machine that adds no forwarding header looks exactly like a local program
whenever the `Host` it hands over is a loopback name. That happens when the
proxy rewrites `Host` (a bare `proxy_pass http://127.0.0.1:8000;` does), and
it also happens when the proxy passes `Host` through and a visitor simply
sends `Host: localhost`. Either way that visitor gets the open dashboard as
an admin. The ledger cannot tell the two apart. Make the proxy send
`X-Forwarded-For`, or set `AGENTICLEDGER_API_KEY`. See
[Reverse proxy](#reverse-proxy).

With no API key set, a web page on another site is refused outright: it
cannot read the dashboard, open the live socket, or write hook, telemetry or
model-call records into the ledger. A browser extension or a desktop app's
built-in page (an origin such as `chrome-extension://` or
`vscode-webview://`) is not a web page: it can call the relay and the ingest
endpoints like any other program, and still cannot use the dashboard without
a key. With `AGENTICLEDGER_API_KEY` set, the key decides: a request that
carries the key is answered whatever page sent it. The ledger sends no
cross-origin (CORS) headers, and in our Chromium test that kept a page on
another site from attaching the key at all.

Programs are told from web pages by the headers only a browser page sends
(`Origin`, `Referer`, `Sec-Fetch-Site`). An agent written in Node, in a
container or not, is a program and keeps working under any `Host`.

What this rule refuses that earlier versions allowed:

- A link on another site that points straight at a ledger page other than
  the dashboard itself, such as an export report. Open the dashboard and go
  from there, or paste the address.
- A keyless call to the relay from a desktop app whose page is loaded from
  `file://` (its origin is `null`) or from an `http://` origin such as
  Tauri's `http://tauri.localhost` on Windows. Give the app a provider key
  to send, or set `AGENTICLEDGER_INGEST_KEY` and send it.
- A browser at `http://0.0.0.0:8000`. Use `http://localhost:8000`.

One known limit: the relay tells a hostile page from a program by those
browser headers, not by `Host`. A page that has pointed its own name at
`127.0.0.1` can send a plain `GET` through the relay without them (for
example the model list of a local model server that needs no key). The
ledger adds no credential to such a request, and writes (`POST`) from such
a page are refused. We read this from the browser fetch rules and did not
reproduce it in a live browser.

The same rule guards the one credential the ledger holds for callers. In
direct Bedrock capture the ledger signs with its own AWS credentials, so a
caller that is not local needs an ingest key or team card
(`x-agenticledger-ingest-key`). That includes agents calling a ledger in
Docker, where the host arrives over the container network, and an agent in
a container calling a ledger on the host as `host.docker.internal`. A
dashboard pairing key does not authorize Bedrock calls. The published Docker
image does not include the AWS signing library, so a ledger in that image
cannot sign Bedrock calls itself: use `AGENTICLEDGER_BEDROCK_GATEWAY_URL`
there, or build an image with the `bedrock` extra. With
`AGENTICLEDGER_BEDROCK_GATEWAY_URL` set the ledger signs nothing and
forwards each call with the caller's own headers, so no ledger key is
needed unless you set `AGENTICLEDGER_INGEST_KEY`. A ledger with no AWS credentials and no gateway has nothing to
lend: every caller gets the same message, which names both ways to set
Bedrock up.

#### Pairing another device

`agenticledger share` opens a private https tunnel from this machine and
prints a pairing link and QR code. It works with the default
this-machine-only setting, because the tunnel connects from the same
machine.

`agenticledger share --wifi` and the dashboard's **Pair a device** button
give a same-network link instead. They only do so when the ledger is open to
the network. While it listens on this machine only they print no link, say
so. The terminal prints the two commands above, and the dashboard links to
the **listening on** row in Settings. The pairing link carries the pairing
key after the `#`, which a browser never sends to a server.

For LAN convenience there is also an optional built-in, dashboard-only
HTTPS listener. Set `AGENTICLEDGER_TLS=1` (also accepts `true` or `auto`)
to serve the dashboard over HTTPS on `AGENTICLEDGER_TLS_PORT` (default
8443) alongside the plain-HTTP agent port. A self-signed certificate is
generated once under `~/.agenticledger/tls` and reused across restarts, so
a phone warns only once. It secures dashboard traffic on the LAN but is
not a substitute for a public CA.

#### Reverse proxy

The proxy must tell the ledger three things about each visitor, or the
ledger cannot tell a visitor from a program on its own machine:

| Header | Why |
|---|---|
| `Host` (the public name and port, unchanged) | The dashboard checks that a browser request comes from its own pages, by comparing the page's address, port included, with `Host`. A proxy that rewrites `Host` to `127.0.0.1:8000` breaks that check and also makes every visitor look local. If yours must rewrite it, send `X-Forwarded-Host` with the public name. `AGENTICLEDGER_PUBLIC_URL` only tells the ledger its public address so the dashboard works: it does not mark anyone as remote, so with it you still need `X-Forwarded-For` or an API key. |
| `X-Forwarded-For` | Marks the visitor as remote, so the dashboard asks for a key. Without it, a visitor who sends `Host: localhost` is treated as a program on the ledger's own machine. |
| `X-Forwarded-Proto` | Says the visitor used https. |

Set `AGENTICLEDGER_API_KEY` and `AGENTICLEDGER_INGEST_KEY` for any ledger
behind a proxy. Without an API key, visitors need the pairing key.

If the dashboard's views show "Refused: this request came from a web page
on another site" and nothing updates, the proxy is hiding the public name
or its port. The ledger's log then has a line that starts with "Live
updates refused" and names the page address and the `Host` it saw. Pass
`Host` through with its port, or set `AGENTICLEDGER_PUBLIC_URL` to the
dashboard's address, port included. With `AGENTICLEDGER_API_KEY` set and no
sign-in provider, the dashboard and its live updates kept working in our
test even through a proxy that rewrites `Host`, because the dashboard opens
them with a one-time ticket it gets with the key. We did not test a sign-in
provider behind a proxy.

Caddy (automatic certificates). `reverse_proxy` keeps `Host` and adds the
two forwarding headers by default, and passes WebSockets through:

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
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        # the dashboard's live updates use a WebSocket at /ws
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        # streaming responses (SSE) pass through untouched
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
```

`proxy_buffering off` matters: agents stream, and buffering breaks
token-by-token passthrough.

`Host $http_host` keeps the port. nginx's `$host` drops it, and on any
public port other than 443 or 80 the dashboard then refuses every browser
request, because the page's address no longer matches `Host`.

If you used an earlier version of this nginx block, replace it with the
whole block above before you upgrade. The earlier block set only `Host`,
and that is not safe with this release:

- Without `X-Forwarded-For` the ledger cannot see that a visitor is remote.
  A visitor who sends `Host: localhost` is then treated as a program on the
  ledger's own machine and gets the open dashboard as an admin. This is so
  whenever the block answers names other than its own, which a single-site
  nginx does by default. Add the two `X-Forwarded` lines, or set
  `AGENTICLEDGER_API_KEY`.
- It used `Host $host`. On a public port other than 443 or 80, switch to
  `$http_host` or set `AGENTICLEDGER_PUBLIC_URL` with the port.
- It had no WebSocket lines (`proxy_http_version`, `Upgrade`,
  `Connection`), so live updates never connected through it. Adding only
  the `X-Forwarded` lines does not change that.

### Lock the doors

Every deployment that leaves localhost should set:

| Variable | What it closes |
|---|---|
| `AGENTICLEDGER_API_KEY` | Dashboard, read, and management endpoints require the admin key; scoped tokens can then be minted for narrower roles. |
| `AGENTICLEDGER_INGEST_KEY` | The proxy forwards traffic only when the caller presents the matching `x-agenticledger-ingest-key` header - closes the open-relay hole where anyone who can reach the proxy can spend your LLM credits. |
| `AGENTICLEDGER_HOST=127.0.0.1` | The default for a native process: listen on this machine only. In Docker, keep the container's default listener and publish with `-p 127.0.0.1:8000:8000`. |
| `AGENTICLEDGER_EXPORT_HMAC_KEY` | Compliance exports get a keyed tamper-evident integrity tag instead of a plain hash. |
| `AGENTICLEDGER_REPLAY_API_KEY` | Off by default. When set, `POST /api/replay` (editor role and above) can re-execute captured calls, spending real tokens on this key. Use a dedicated key with its own spend limit on your provider console, not your production agent key - replay spend then stays separately visible and separately capped. Agents' own keys are never stored, with or without this. |
| `AGENTICLEDGER_ALLOW_MODELS` / `AGENTICLEDGER_DENY_MODELS` / `AGENTICLEDGER_ALLOW_PROVIDERS` / `AGENTICLEDGER_DENY_PROVIDERS` | Which models and providers the fleet may call at all (globs, deny wins). A call outside the lists is refused with the rule named before any quota is spent; team cards can narrow the lists per team. |

Two controls are live state rather than settings. **Stop all calls**
(`POST /api/stop`, unscoped editor or administrator) refuses every LLM call at the wall until
lifted with `DELETE /api/stop`. While it is on, any other POST the proxy
would pass on (embeddings, images) is refused too, without a record; it is persisted in the store, so a rolling
restart cannot lift it quietly, and `agenticledger status` and `/health`
(`calls_stopped`) report it. Every refused model call, whatever the wall, is recorded
as a `blocked:` row. Every refusal is counted in `/metrics` as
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

For failover, deploy a [tenant cluster](tenant-clusters.md) with one active
replica and a standby per dedicated PostgreSQL database. The guide includes
Kubernetes resources, isolation requirements and a staging handoff drill.

[Gateway publications](intelligent-gateway.md#publishing-and-rollback) take
effect on the active process. The database stores each revision with its audit
entry. A newly started proxy loads the latest publication. Keep equivalent
startup configuration on the standby, including any local embedding service.
A database restore also restores routing history. Verify the active rules and
provider destinations before admitting traffic.

For standalone mode run **one replica** for consistent enforcement.
[Shared budgets](enterprise-governance.md) coordinate reservations, approvals
and audit writes across workers using the same database. Local budgets
remain the default. Rate limiting, loop tracking, gateway rotation and
semantic caches still keep state in each worker. A live stop takes effect
on the receiving worker. Other workers load persisted stop markers on
startup, so they can continue dispatching until restarted.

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
- [ ] If agents use the [tool gateway](agent-governance.md): every tool server secret named by `key_env` set, and `agenticledger agents check-policy` passes on the machine that runs the ledger
- [ ] `/metrics` scraped; `/health` wired to your orchestrator's probes
- [ ] Active replica sized with headroom, standby and failover tested if using tenant mode
