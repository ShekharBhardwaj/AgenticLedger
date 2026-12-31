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

### A tool server next to the gateway

A tool server on the same machine, the same container network or the
same cluster is often reached by plain `http`. Mark such a server as
local.

```toml
[agents.servers.browser]
url = "http://browser:8931/mcp"
local = true
timeout_seconds = 120
```

- Plain `http` is accepted only with `local = true`. Every other
  destination still needs `https`. An inbox takes the same setting.
  `local = true` also works with `https`, to hold an internal server to
  the same address check.
- The host can be any host name, or an address. By default an address
  must be loopback (`127.0.0.1`, `::1`) or in a private range
  (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`).
- If your network uses other ranges, list them once for the gateway:

  ```toml
  [agents]
  local_networks = ["100.64.0.0/10"]
  ```

  Up to 32 ranges, added to the defaults. A range wider than `/8` for
  IPv4 or `/16` for IPv6 is refused. Link-local addresses
  (`169.254.0.0/16`, `fe80::/10`) are never local, because cloud
  metadata services live there.
- An address written in the URL is checked at startup. A name is looked
  up at each call. If every address it points to is inside the allowed
  ranges, the gateway connects to those checked addresses and no
  others. It tries them in the order the lookup returned them and moves
  to the next only when a connection cannot be made, which sends
  nothing. The name still travels as the `Host` header, and an `https`
  certificate is still checked against the name.
- If any address is outside the allowed ranges, nothing is sent, the
  caller gets HTTP 502 and the audit trail records
  `agent_destination_refused`.
- The credential in `key_env` travels unencrypted on that network.
  Use this only where you control the network between the gateway and
  the tool server.
- `timeout_seconds` sets how long one operation may take, from 1 to
  600. The default is 30. It works for any server, local or not.
- **Settings → Agent permissions** lists each tool server with how it
  is reached and its time limit.

### A tool server that keeps a session

Some tools keep something alive between calls. A browser tool keeps
its browser: open a page in one call, click in the next, read in the
third. By default the gateway opens a session with the tool server for
each call and closes it after, so that page would be gone. Such a
server opts in to a session that lasts:

```toml
[agents.servers.browser]
url = "http://browser:8931/mcp"
local = true
sessions = true
session_minutes = 15
timeout_seconds = 120
```

Think of a hotel room key. The front desk (the gateway) hands the
agent a key card. The room behind it (the tool server's session) stays
as the guest left it between visits. The card is not the room's own
lock code, and the desk still checks the guest at the door each time.

- **Starting.** The agent's MCP client sends `initialize` as usual.
  For a server with `sessions = true` the answer carries an
  `Mcp-Session-Id` header. The client sends that header with every
  later request, which MCP clients do by themselves.
- **Two IDs.** The ID the agent holds is the gateway's own. The tool
  server's ID never leaves the gateway, and the agent's ID is never
  sent to the tool server. Neither is written to the record, the audit
  trail or the dashboard. Those show a short reference instead.
- **One owner.** A session belongs to the credential that started it.
  Anyone else presenting the ID gets the same answer as for an ID that
  does not exist: HTTP 404. A caller an identity service vouches for
  is known by its issuer and subject, because its tokens are replaced
  as they run out.
- **No saved checks.** Every call in a session is decided by the
  grants or the rules, checked against the stops, audited and
  recorded, one by one, exactly like a call outside a session.
- **One call at a time.** Calls in the same session run in order. A
  second call waits for the first, inside its own time limit.
- **Ending.** A session ends when:

  | Ending | Shown as |
  |---|---|
  | The agent's client closes it (`DELETE /agents/mcp/browser` with the header) | `client` |
  | No call has used it for `session_minutes` (1 to 1440, default 15). Only a request passed on to the tool server counts as use. A `ping` and a refused call do not | `idle` |
  | Its ledger credential is revoked or expires | `credential` |
  | Stop all calls is switched on | `stop` |
  | An operator closes it in **Settings → Agent permissions** | `operator` |
  | The tool server has dropped its side | `lost` |
  | A `local` tool server's name now leads outside the allowed network ranges | `not_local` |
  | The ledger shuts down | `shutdown` |

  The gateway looks over open sessions every five seconds, so the
  `idle`, `credential` and `stop` endings take effect within about
  five seconds. The others happen at once. A call with a revoked
  credential or during a stop is refused at once, as always. A call
  already running is never cut by an ending: it finishes, then the
  tool server is told the session is over.

  A caller from an identity service has no ledger credential to
  revoke. Each of its calls needs a token that is still in date, and
  its session ends when unused, or by any other ending above.
- **A request with no session ID.** On a server that keeps sessions,
  every request except `initialize` and `ping` needs the
  `Mcp-Session-Id` header. Without it the agent gets HTTP 400.
- **A session that is gone.** The agent gets HTTP 404 and its client
  starts a new session with `initialize`. The gateway never repeats a
  tool call by itself. If the tool server says the session is gone,
  the call did not run (`session_lost`). If the gateway had already
  ended it, nothing was sent (`session_ended`).
- **A call that fails** for another reason, such as a timeout, leaves
  the session open. The agent decides what to do next.
- **How many.** Each agent may hold 8 sessions at once, however many
  credentials it has. A caller from an identity service is counted by
  its issuer and subject. Change it for the gateway with
  `sessions_per_agent`, from 1 to 64:

  ```toml
  [agents]
  sessions_per_agent = 4
  ```

  One more is refused with HTTP 429 until one is closed. The ledger
  holds at most 1,024 in all.
- **Kept in memory.** Sessions live in one ledger process. After a
  restart or a failover they are gone and clients start again. Send an
  agent's traffic to one ledger instance.
- **Seen by the operator.** **Settings → Agent permissions** lists
  open sessions with the agent, the server, when each was opened and
  last used, and how many calls it has carried. **Close session**
  ends one. The timeline, the report and the record name the session
  each call used, so a reader can tell which calls shared one browser.

Servers without `sessions = true` behave exactly as before.

### A tool server the gateway starts itself

Most published tool servers are programs that speak over their input and
output. The gateway can run them:

```toml
[agents.servers.notes]
command = ["npx", "-y", "some-notes-server"]
env = { NOTES_TOKEN = "$AGENTICLEDGER_AGENT_SECRET_NOTES", NOTES_LANG = "en" }
cwd = "/srv/notes"
```

- **Its own environment.** The program gets `env` and the few variables a
  program needs to start, such as `PATH` and `HOME`. It does not inherit
  the ledger's keys. A value that starts with `$` is read from a variable
  whose name starts with `AGENTICLEDGER_AGENT_SECRET_`.
- **One program for each agent.** Two agents never share a process. Two
  clients of the *same* agent do share one by default, and can see what it
  remembers. Set `sessions = true` to give every connection its own.
- **Kept warm.** A program stays up for ten minutes after its last call.
  The next call does not wait for it to start.
- **After a crash.** The call that crashed it is reported as unconfirmed
  and never repeated. The next call gets a new program. What the program
  printed as an error is in the ledger's log.

### Tools from an OpenAPI file

A web API with an OpenAPI 3.0 or 3.1 file needs no tool server:

```toml
[agents.servers.orders]
url = "https://orders.example.org/api"
openapi = "/etc/agenticledger/orders.json"
key_env = "AGENTICLEDGER_AGENT_SECRET_ORDERS"
key_header = "X-Api-Key"                        # leave out for a bearer key
```

- Each operation becomes a tool named by its `operationId`. Parameters are
  plain arguments. A JSON body is the argument `body`.
- Calls go to `url` and nowhere else. Addresses inside the file are
  ignored.
- An unknown or missing argument is refused before anything is sent.
- An operation the gateway cannot offer faithfully, such as a file upload,
  is left out. The rest still work. **Settings → Agent permissions** lists
  what was left out and why.
- `GET` tools are marked read-only and `DELETE` tools destructive, so
  clients can ask before running them.

### One address for every tool server

An agent can connect to `/agents/mcp` instead of `/agents/mcp/{server}`.
It then sees every tool it may use, on every server, named
`server__tool`. Grants, rules, records and limits are the same.

If one server is down, the others are still listed, and the answer names
the missing one under `_meta` → `agenticledger/unavailable`.

### Search instead of a long list

Every tool in the list takes room in the model's context. With many tools,
add the header `x-agenticledger-tools: search` to the client's settings for
`/agents/mcp`. The agent then sees two tools:

- `find_tools` takes a few words and returns the best matches with their
  full definitions.
- `call_tool` calls one of them by name.

Only tools the agent may use are found. A call is decided, limited and
recorded under the tool's own name, as if it had been called directly. The
search compares words, not meaning, so a tool needs a useful name or
description. If nothing fits, the agent is told to try other words.

### Tools that change after they were approved

A tool's description is read by the model, so a tool server that changes
it can change what your agent does. The gateway remembers each definition
it first saw and compares it at every listing.

```toml
[agents]
pin_tools = "block"
```

| Value | What happens to a changed, added or suspicious tool |
|---|---|
| `warn` (default) | It is audited and shown in the dashboard. Agents still see it |
| `block` | It is held back from listing and calling until accepted |
| `off` | Nothing |

Suspicious means characters nobody can see, or text that orders the model
to hide something from the user. **Settings → Agent permissions** shows the
text before and after. **Accept this definition** accepts exactly the one
you read: if it changed again meanwhile, nothing is accepted. A server can
have its own `pin_tools`.

The first sight is trusted. A tool that was malicious from the beginning
is caught only if its text is suspicious. With `block`, a tool that nobody
has listed yet is not called either. The agent is told to list the tools
first, which is what MCP clients do anyway.

### Limits on calls

```toml
[[agents.limits]]
tool = "orders/refund"
per_hour = 10

[[agents.limits]]
repeats = 5
```

- `agent` is one configured agent, or `issuer:subject` for one that signs in
  with an identity service, or left out for each agent. `tool` is
  `server/tool`, `server/*`, or left out for all tools together.
- `per_minute`, `per_hour` and `per_day` count calls in fixed windows.
- `repeats` counts identical calls, with the same arguments, in ten
  minutes. It stops an agent that is stuck.
- The counts are in the database, so replicas share them and a restart
  does not reset them. A call over a limit is not sent. The agent is told
  the limit and when it starts again, and the record says `limit` or
  `repeats`.

### Rehearse a session

Send `x-agenticledger-rehearse: <session-id>` with a tool call, and the
gateway answers from that session's record. The tool does not run. This
lets you try a new model or prompt against yesterday's tool answers,
refunds included.

- Only the agent that made the original call can rehearse it, and it still
  needs the grant.
- A call that was not recorded is refused (`no_recording`), never sent.
  So are resources and prompts, which cannot be rehearsed.
- The outcome is `rehearsed`, so nobody mistakes it for a real call.
- It needs full capture. A call whose arguments were redacted in the record
  is refused, because two different calls could look the same there. A
  result cut short or redacted in the record is not the original.

### Bring the settings you already have

```sh
agenticledger agents import .mcp.json --agent assistant --discover
```

Reads the MCP settings of Claude Code, Claude Desktop, Cursor and VS Code,
and prints the matching `[agents]` settings. Secrets are never printed: each becomes a variable name to set.
`--discover` starts or reaches each server once and fills in its tools.
What cannot be carried over is named. Nothing is written.

### Try all of it

```sh
python examples/tool-gateway/try_it.py
```

starts a ledger of its own with a small tool program and a small web API,
and checks each claim above that it can. It needs no provider key.

## Change settings without a restart

Edit the `[agents]` section or the rules file, then open **Settings → Agent
permissions → Settings file**. **Look for changes** names what is different.
**Apply these changes** puts exactly that in force. If the file changed again
in between, nothing is applied and you look once more. A file with a mistake
changes nothing, and the page says what is wrong.

- Calls that are running finish under the earlier settings. The next call uses
  the new ones. A permission you removed is gone at once.
- Tool servers that did not change keep their programs and open sessions.
  A session with a changed or removed server ends, and the agent starts a new one.
- A key for a new tool server is read from the environment, so a new variable
  still needs a restart. The page says when one is missing.
- With several copies of the ledger, apply the change on each copy.

The same through the API: `POST /api/agents/reload` with `{}` returns the
changes and a `mark`. Send `{"apply": "<mark>"}` to apply them. Settings are
never accepted in the request itself, because they can name programs to run.
Only a person with access to the file can change what it says.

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
| `POST /api/agents/check` | The same test with the agent in the body, and optional `roles`, `attributes` and `arguments`. For a caller from an identity service, add `issuer` (the service's name) and give the token's subject as the agent. See "Entitlements by role and attribute" |
| `POST /api/agents/support/credentials` | Issue one token with `{"hours":24}`. Range 1–720, default 24. Optional `roles` and `attributes`, and `person_id` for the person the agent works for. Their name is then on every call, and the credential ends when they are removed |
| `DELETE /api/tokens/{token_id}` | Revoke a credential |
| `DELETE /api/agents/sessions/{ref}` | Close one open session with a tool server, by the reference `GET /api/agents` lists |

Pass the resulting token in `Authorization: Bearer <agent-token>` from a
server process. Browser origins and query strings are refused. The token
confers no dashboard, trace-reading or general model proxy privileges.
Use `GET /agents/me` to check the authenticated identity and its grants.

## Entitlements by role and attribute

The lists above give each agent an exact set of tools. That is enough
for a few agents. It runs short in three places:

- Five agents that may all read mail need the same list written five
  times.
- A grant is all or nothing. "May send email" cannot be narrowed to
  "may send email to our own domain, for this one mission".
- The ledger only knows agents it named itself. It cannot accept an
  agent that your identity service vouches for.

Entitlements solve all three. A caller arrives with **roles** and
**attributes** from a verified credential, and **rules** in a policy
file decide what it may do. This is how other gateways in front of
tools work, and the rules are written in
[Cedar](https://www.cedarpolicy.com), an existing policy language. The
ledger evaluates them itself. There is no separate policy service to
run.

Install the extra first: `pip install 'agentic-ledger[policy]'`. The
Docker image includes it.

### Settings

```toml
[agents]
roles = ["mail-drafter", "mail-sender"]
policy_file = "/etc/agenticledger/agents.cedar"
policy_mode = "enforce"

[agents.attributes]
environment = "string"
run_id = "string"

[agents.servers.mail]
url = "http://mail-tools:8931/mcp"
local = true

[agents.identities.lyra]
[agents.identities.mission-sender]
```

- `roles` names every role a rule or a credential may use.
- `[agents.attributes]` names every attribute and its type: `string`,
  `number` (whole numbers), `boolean` or `strings` (a list of names).
- With a policy file in `enforce` mode, an identity keeps its name and its `inbox`. Its
  `tools`, `resources`, `prompts`, `handoffs` and `templates` lists
  are removed. Lists left in place stop startup, with a message naming
  what to remove. Lists and a policy file are never both in force.
- The policy file is read at startup. A change needs a restart.
- `policy_file` must be a full path, and the file at most 1 MB.

### Rules

```cedar
// Anyone with the drafter role may read and draft mail.
@id("drafters-read-and-draft")
permit (
  principal in Ledger::Role::"mail-drafter",
  action == Ledger::Action::"call_tool",
  resource in Ledger::Server::"mail"
) when { ["read", "draft"].contains(resource.name) };

// The sender role may send, for production missions, to our own domain.
@id("senders-send-to-our-domain")
permit (
  principal in Ledger::Role::"mail-sender",
  action == Ledger::Action::"call_tool",
  resource == Ledger::Tool::"mail/send"
) when {
  principal has environment && principal.environment == "prod" &&
  principal has run_id &&
  context.arguments.to like "*@example.org"
};

// Nobody deletes mail, whatever else is permitted.
@id("nobody-deletes-mail")
forbid (
  principal,
  action == Ledger::Action::"call_tool",
  resource == Ledger::Tool::"mail/delete"
);
```

- **Refused unless permitted.** With no rule that permits it, a call
  is refused.
- **Forbid wins.** If any forbid rule matches, the call is refused,
  even when a permit rule matches too.
- **Every rule has a name.** Put `@id("a-short-name")` above it. The
  audit trail and the record use these names, so a rule without one
  stops startup.
- **A caller is let in at a server only when a rule could permit it
  something there.** A permit rule counts when it names that server,
  or one of its tools, or names no server at all, and nothing the
  caller's own roles and attributes settle has already ruled it out.
  A forbid rule on a whole server, with no condition, keeps out every
  caller it applies to. Anyone else gets HTTP 403 at the server.
- **Names the record can carry.** A tool or prompt is shown and
  delivered only when its name is 1 to 128 letters, digits, dots,
  underscores and hyphens. Any other name is refused, so no call is
  ever delivered without its name on the record.

What a rule can name:

| In a rule | Meaning |
|---|---|
| `Ledger::Role::"mail-sender"` | A role from the `roles` setting |
| `Ledger::Agent::"lyra"` | A configured identity |
| `Ledger::Agent::"team:workflow-7"` | A caller from the identity service named `team`, by its subject |
| `Ledger::Server::"mail"` | A configured tool server. `resource in` it covers everything on that server |
| `Ledger::Tool::"mail/send"`, `Ledger::Prompt::"mail/greet"`, `Ledger::Resource::"files/file:///handbook"` | One tool, prompt or resource: the server, a slash, then the name or address |
| `Ledger::Action::"call_tool"`, `"read_resource"`, `"get_prompt"`, `"send_handoff"` | The four things a caller can do. For `send_handoff` the resource is the receiving agent, as `Ledger::Agent::"billing"` |

What a rule can read:

| In a rule | Meaning |
|---|---|
| `principal.<attribute>` | A declared attribute. Test with `principal has <attribute>` first when it may be absent |
| `principal.issuer` | `"agenticledger"` for a credential the ledger made, or the name of the identity service |
| `principal.name` | The identity's name, or the token's subject |
| `resource.name`, `resource.uri`, `resource.server` | The tool or prompt name, the resource address, the server |
| `context.arguments` | The call's arguments, for tools and prompts |

Roles and attributes are only ever read from a verified credential. A
header is never used, because an agent can write any header it likes.

**A rule that cannot be evaluated refuses the call.** A rule that
reads an argument the call did not send, or expects one address and
receives a list, reports an error. Cedar would skip that rule and
decide with the rest, and a skipped forbid rule forbids nothing. So
the ledger refuses any call whose evaluation reported an error, and
records which rule it was.

**How arguments reach the rules.** The tool server always receives the
arguments exactly as sent. The copy shown to the rules is prepared,
because Cedar is stricter than JSON:

- An empty value (`null`) is left out. A rule sees that argument as
  missing.
- A fractional number, or a whole number too large for Cedar, is shown
  as text.
- An argument name that starts with two underscores refuses the call.
  Cedar reads such names as instructions to build its own kinds of
  value, and an agent must only ever hand the rules plain data.

**Checked at startup.** A policy file stops the ledger from starting
when it does not parse, has no rules, has a rule without a name, or
names a role, server, attribute or action the configuration does not
have. Check a file without starting anything:

```bash
agenticledger agents check-policy
```

The check reads rules, not secrets, so it also runs where the tool
server secrets are not kept, such as a build machine. It lists each
secret it could not check. The ledger itself does not start without
them.

Two things are not checked at startup:

- **Argument names.** A rule that misspells an argument passes startup
  and then never permits. It fails safe. Log-only mode, below, shows
  it on the first matching call.
- **Tool names.** The ledger does not keep a list of each server's
  tools, so `Ledger::Tool::"mail/sned"` passes when `mail` is a
  configured server. The permission check in the dashboard is the way
  to try a rule.

Rules cannot loop over a list. "This one recipient matches
`*@example.org`" works. "Every recipient in this list matches" cannot
be written. What does work for a list is a fixed set, for example
`["dana@example.org", "sam@example.org"].containsAll(context.arguments.to)`.

### Credentials that carry roles and attributes

Issue a credential with the roles and attributes it should carry:

`POST /api/agents/mission-sender/credentials` with
`{"hours": 24, "roles": ["mail-sender"], "attributes": {"environment": "prod", "run_id": "mission-41"}}`

In the dashboard, tick the roles and fill the attributes under
**Manage credentials** before choosing **Issue 24-hour credential**.

They are stored with the credential and cannot be changed after. To
change them, issue a new credential and revoke the old one. A role or
attribute that the configuration no longer declares stops counting.

### Callers from an identity service

Tell the ledger which identity services it trusts:

```toml
[agents.issuers.team]
issuer = "https://identity.example.org"
audience = "https://ledger.example.org/agents"
keys_url = "https://identity.example.org/.well-known/jwks.json"
# keys_file = "/etc/agenticledger/team-keys.json"
# roles_claim = "roles"
```

The agent then presents a signed token (a JWT) from that service as
its bearer credential, in place of a ledger credential.

- The ledger checks the signature, the issuer, the expiry, and that
  the token was made for this gateway (`audience`). A token made for
  anyone else is refused.
- Three signing methods are accepted: RS256, ES256 and EdDSA. Any
  other is refused. RSA keys must be at least 2048 bits.
- The caller's name is the token's subject. Its roles come from the
  `roles` claim, or from the claim named in `roles_claim`. A dotted
  name such as `realm_access.roles` reads a nested claim. Roles the
  configuration does not declare are ignored.
- Each declared attribute is read from the claim of the same name. A
  claim of the wrong type refuses the token. Other claims are ignored.
- `keys_file` reads the public keys (a JWKS document) from a local
  file, so tokens are checked with no outside call at all. Replace the
  file to change keys. No restart is needed.
- `keys_url` must be an `https` address. Plain `http` is accepted only
  for `localhost`, `127.0.0.1` and `::1`, for trying things out on one
  machine. Keys are fetched when first needed and kept for ten minutes. An unknown key ID asks again, at
  most once a minute. If the service cannot be reached, keys already
  fetched are used for up to one hour, then tokens are refused.
- `keys_file` must be a full path.
- Thirty seconds of clock difference are forgiven when the expiry and
  the not-before time are checked.
- The token is never passed on to a tool server.
- Identity services need a policy file. The lists cannot describe a
  caller the configuration never named.

**What the ledger does not check.** It does not ask the identity
service whether a token was revoked, and it does not limit how long a
token may live. Keep token lifetimes short at the identity service.

**A caller from outside is never taken for a local identity.** In
rules, in handoffs, in the record, in the audit trail and in the
dashboard it is written with its issuer: `team:workflow-7`. A rule for `Ledger::Agent::"lyra"` does not apply
to a token whose subject is `lyra`, and that token cannot read lyra's
inbox.

To keep a role for credentials the ledger issues itself, add a rule:

```cedar
@id("only-the-ledger-grants-sender")
forbid (principal in Ledger::Role::"mail-sender", action, resource)
unless { principal.issuer == "agenticledger" };
```

### Moving from lists to rules

1. Write the rules the lists already mean:

   ```bash
   agenticledger agents export-policy > agents.cedar
   ```

   The output decides exactly as the lists do, one rule for each
   agent and kind of grant.
2. Set `policy_file` to that file and `policy_mode = "log_only"`. The
   lists still decide. The policy file is worked out for every call
   and compared. Each call where the two disagree is written to the
   audit trail as `agent_policy_differs`, with what each would have
   done and the rule names. **Settings → Agent permissions** shows the
   count.
3. Edit the rules. When the differences are gone or understood, set
   `policy_mode = "enforce"` and remove the lists.

While `log_only` is set the lists decide, and the lists cannot name a
caller from an identity service. Such a caller is refused until the
mode is `enforce`.

### What the caller and the operator see

- **A refusal** reaches the agent as "Access denied". It does not name
  the rule, so an agent cannot probe the policy.
- **Tool lists** are filtered by the same rules. An agent is shown a
  tool unless the rules refuse it whatever the arguments are.
- **The audit trail** records each decision with the rule names, for
  example `rules=senders-send-to-our-domain` or
  `reason=forbidden rules=nobody-deletes-mail`. A rule that could not
  be evaluated is marked with `!`. Argument values stay out of the
  audit trail.
- **The record** of each call keeps who vouched for the caller
  (`issuer`), the roles and attributes it arrived with (`attributes`)
  and the rules that decided (`decided_by`). The timeline and the
  session report show them.
- **Check permission**, in **Settings → Agent permissions**, takes a
  caller, its roles and attributes, a target and sample arguments. It
  answers allowed or refused and names the rule. Nothing is sent. The
  same check is `POST /api/agents/check`.
- **A handoff** is decided when it is sent. With a policy file, a
  queued message that was permitted when sent stays deliverable after
  a later rule change.
- Resource templates are not available with a policy file.

### Approval by a person

The ledger does not approve tool calls and does not wait for anyone.
A system that needs a person's yes arranges it with entitlements:

- The agent that writes has a role that may draft and may not send.
- The identity that sends is one the agent does not have. The workflow
  obtains it only after the person has agreed, as a short-lived
  credential that names the mission.
- The ledger refuses the first and permits the second. Both are in the
  record, under their own identities.

## Connect a tool client

### By signing in

Name the people who may connect as an agent, and nobody has to paste a credential:

```toml
[agents.identities.helper]
tools = ["orders/lookup"]
people = ["dana@example.com", "group:platform"]   # or ["*"] for everyone who can sign in
```

`people` holds the names shown under **Settings → People and keys**, or `group:` and a group
from your identity provider. Then each person adds the address and signs in once:

```bash
claude mcp add --transport http ledger https://ledger.example.com/agents/mcp
```

```bash
claude mcp login ledger
```

A browser opens. After signing in to the ledger they see which program is asking and as which
agent, and allow it. The program gets a credential in their name for 30 days. Every call is
recorded under that person, and the credential ends as soon as they or an administrator end it, they
are removed, or `people` no longer names them. The program then asks for a new sign-in.

- Set `AGENTICLEDGER_PUBLIC_URL` to the address people use, and give clients the same address.
- Only programs on the person's own computer can connect this way. An online service cannot.
- The agent has the same tools for everyone who connects as it. For different tools, use
  different agents.
- With several copies of the ledger, send a person's requests to one copy while they sign in.

### With a credential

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
read still requires an exact grant. Subscriptions, standing streams
and server-initiated requests remain unsupported. A client session
that lasts is offered only for a server with `sessions = true`. See
"A tool server that keeps a session".

Settings for two common clients, and how each behaves when a call is
refused or a session ends, are in the
[Claude Code](integrations/claude-code.md) and
[Codex CLI](integrations/codex-cli.md) pages.

After initialization, an example request body is

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"lookup","arguments":{"order":"7332"}}}
```

Clients that speak MCP 2025-11-25 are answered in that version, and tool
servers that still speak an older one are understood.

Discovery filters the upstream catalog to the agent's grants. Calling a
hidden tool directly returns JSON-RPC error `-32003`. Each operation opens
its own upstream session, unless the server keeps sessions. JSON replies and individual responses from SSE
streams are supported. Discovery is limited to ten upstream pages. The
gateway caps incoming bodies at 256 KiB, each upstream result at 2 MiB,
and an operation at 30 seconds unless the server sets `timeout_seconds`.
Tool arguments still need validation by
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

## The record of each tool call

The audit trail answers "who called which tool, and was it delivered".
The record answers "what did the agent send, and what came back". The
gateway writes one record for every `tools/call`, `resources/read` and
`prompts/get`. A tool list is not a call and gets no record.

Each record holds:

| Field | Meaning |
|---|---|
| `agent`, `token_id` | Who called, from the verified credential. Never from a header |
| `issuer`, `attributes` | Who vouched for the caller (`agenticledger`, or the name of an identity service), and the roles and attributes it arrived with |
| `decided_by` | What decided: `grants` for the configuration's lists, or the names of the rules in the policy file. A name that starts with `!` is a rule that could not be evaluated |
| `server`, `tool`, `kind` | What was asked for. `kind` is `tool`, `resource` or `prompt` |
| `session_id`, `run_id`, `user_id` | The caller's own labels, described below |
| `arguments`, `result` | What went in and what came back |
| `outcome`, `reason` | How it ended, and why when it did not go through |
| `tool_session` | The ledger's reference for the kept session the call used, or empty. Calls with the same reference shared the tool server's state. It is not a session ID and opens nothing |
| `latency_ms`, `truncated` | How long it took, and whether a long value was cut short |

**Outcomes.**

| Outcome | Meaning | Reasons |
|---|---|---|
| `delivered` | The tool server answered | |
| `tool_error` | The tool server answered with an error of its own | |
| `failed` | No confirmed answer | `no_confirmed_result` (it may or may not have arrived), `destination_not_local` (nothing was sent), `session_ended` (the kept session had ended, nothing was sent), `session_lost` (the tool server had dropped the session, the call did not run) |
| `rehearsed` | Answered from an earlier recording. The tool did not run | |
| `denied` | Refused by the agent's grants or by the rules. Nothing was sent | `not_granted`, `no_server_access`, `forbidden` (a rule forbids it), `policy_error` (a rule could not be evaluated), `unsafe_arguments` (an argument name starts with two underscores), `rejected_arguments` (they do not fit the tool), `limit` or `repeats` (a limit is used up), `tool_changed` (its definition waits to be accepted), `tool_unseen` (nobody has listed it yet), `sensitive_arguments` (a guardrail found a secret), `no_recording` (nothing to rehearse) |
| `stopped` | Refused or cut off by an operator stop | `operator_stop`, `run_stopped`, `interrupted` (it may or may not have arrived) |
| `sent` | The call went out and no outcome is recorded yet | |

**Labels.** To file a call under the right session, the agent's tool
client sends the same headers it sends on model calls:

```text
x-agenticledger-session-id: mission-42
x-agenticledger-run-id: nightly-triage
x-agenticledger-user-id: dana
```

All three are optional, at most 256 printable characters each. They
are labels supplied by the caller, exactly as trusted as they are on
model calls. They decide where a record is shown. They never decide
whether a call is allowed, and they cannot change who the record says
made it.

**Stopping a run.** A run stopped from the dashboard refuses its model
calls. A gateway request that carries that run ID is refused too, with
HTTP 403, and a call is recorded as `stopped`.

**What is kept.** The record follows the capture settings model calls
already follow.

- With `AGENTICLEDGER_CAPTURE_LEVEL=metadata`, `arguments` and `result`
  stay empty. Who, what, when and how it ended are still recorded.
- Redaction rules run on `arguments` and `result` before they are
  stored. The agent and the tool server see the real values.
- A resource address is treated as content. It is kept in `arguments`
  at full capture, and nowhere at metadata-only capture.
- Each of `arguments` and `result` is kept up to 64 KB. A longer value
  is cut, and the record says so. Images, audio and file bodies are
  replaced with their size.
- Credentials and tool server keys are never part of a record.

**Order of writes.** The record is written before the call goes out. If
it cannot be written, nothing is sent and the caller gets HTTP 503.
Once the tool server has answered, the agent gets that answer even if
the record cannot be closed. Such a record stays `sent`, the timeline
marks it "no outcome recorded", and the failure is counted in
`gateway_record_failures` on `/readyz` and
`agenticledger_gateway_record_failures_total` on `/metrics`.

**Where it shows.**

| Place | What you see |
|---|---|
| Session list | A session known only from its tool calls is listed, counted in tool calls, under the agent that made them |
| Session timeline | Each call as a tool step: who, what, the outcome and the reason. When the agent's model traffic already shows the same tool call with the same arguments, the two are one step, marked "gateway". When that cannot be told for certain, both are shown |
| Dashboard search (Cmd or Ctrl + K) | Matches in tools, servers, agents, arguments and results, under "Through the tool gateway". The search box inside the Traces page searches model calls only |
| `GET /api/sessions/{id}/gateway-calls` | The session's records, oldest first |
| `GET /api/gateway-calls?q=text` | Newest matching records. `limit` from 1 to 500, default 50 |
| Session export and report | A `gateway_tool_calls` list. The integrity tag covers it |
| Ledger query server (`/mcp`) | The `get_tool_calls` tool, by session or by search text |
| OpenTelemetry export | One span for each call, in the session's trace |

Project scopes, session deletion, user erasure and retention all cover
the record. User erasure removes records labelled with that user ID.

The telemetry span follows the OpenTelemetry conventions for MCP
(`mcp.method.name`, `gen_ai.tool.name`, `error.type`), which that
project still marks as in development. It also carries who vouched for
the caller and the names of the grants or rules that decided
(`agenticledger.issuer`, `agenticledger.decided_by`), and the
reference of the kept session (`agenticledger.tool_session`). Arguments,
results, resource addresses and the caller's attributes are not
exported.

At metadata-only capture the timeline cannot compare arguments, so a
call that also appears in the agent's model traffic is shown twice,
once from each side.

## Audit and failure handling

Use **Settings → Governance → Audit report** for aggregate
counts, and the audit trail for individual actors, actions and targets.
The gateway omits message bodies, arguments, results and credentials from
its audit events. They are kept in the record described above, under the
capture settings. An audit write is required before credential issuance
and delivery. Revocation and emergency stops are rechecked before outbound
requests. They cannot recall work a backend has already accepted.

Sessions kept with tool servers are audited too: `agent_session_open`,
`agent_session_close` with its reason and the number of calls it
carried, `agent_session_refused` (the limit was reached, or no such
session) and `agent_session_lost`.

A failed dispatch or timeout can leave an unknown outcome. Check the
destination before repeating a side-effecting request. Model budgets and
model rate limits are separate from tool execution. See "Limits on calls"
for tools.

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
