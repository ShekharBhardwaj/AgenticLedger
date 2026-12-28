# Tool gateway for agent teams: design

Status: built, 2026-12-27. Step A (section 1 and the time limit from
section 4), step B (section 2), step C (section 3) and step D
(sessions, section 4) are in the code, first released in the version
after 0.17.0. Where the build differs from this design, sections 3 and
4 say so under "As built". The user guide is
[agent-governance.md](../agent-governance.md), and it is the reference
for how the gateway behaves.

This is a design record. Each "Today" paragraph describes 0.17.0, the
state before this work.

The agent gateway (`proxy/agents.py`, `proxy/agent_transport.py`) can
already decide which agent may call which tool. It cannot yet carry a
real team's daily tool work. This document covers the four changes that
close that gap, in the order they would be built.

## What the gateway is, and is not

The ledger is a gateway. For a tool call it does three things:

1. Checks who is asking, from a verified credential.
2. Checks the policy. The answer is allowed or refused.
3. Passes an allowed call through and records it.

An agent with the right entitlements can do whatever the policy
permits. The ledger does not keep a call for later, and it does not
carry out an action on anyone's behalf. Waiting for a person's yes is
the calling system's job. The ledger's part is to make sure the
identity that asks is entitled to what it asks for.

## The scenario this must pass

A team of agents and its tool servers run close together: on one
machine, on one container network, or in one cluster. One agent
handles email. The owner is reached through a chat bot, and a workflow
engine runs the team.

1. The email agent calls `mail/draft` through the gateway. The call
   goes to a tool server on the same private network.
2. The email agent tries `mail/send`. It is refused. Its role may
   draft and may not send.
3. The owner reads the draft in chat and presses Approve.
4. The workflow sends the approved email with its own identity, which
   holds the sender role for this one mission. It goes out.
5. The same identity tries to send to an address outside the owner's
   domain. It is refused.
6. The owner opens the mission in the dashboard and sees every call in
   the timeline: who made it, what was sent, what came back, and what
   was refused.
7. A second agent drives a browser tool: open a page, click, read. The
   browser is still open between calls.

In 0.17.0 step 1 fails (plain `http` is refused), steps 4 and 5 cannot
be told apart (a grant has no conditions), step 6 shows tool
names only, and step 7 loses the browser after each call. The work is
done when this scenario passes on a real machine, not only in tests.

---

## 1. Local tool servers

**Today.** Every destination must be `https`
(`agent_transport.py`, `Destination.parse`). The rule is right for the
open internet: the gateway attaches a secret to each call, and plain
`http` would show it to anyone on the path.

**Problem.** Tool servers often sit right next to the gateway, on the
same machine, the same container network, or as a service in the same
cluster. They are reached by plain `http` at names such as
`http://browser:8931` or
`http://browser.tools.svc.cluster.local:8931`. Putting certificates on
each one adds work, and most gateways leave that choice to the
operator.

**Design.** A server entry may opt in:

```toml
[agents.servers.browser]
url = "http://browser:8931/mcp"
local = true
```

- `local = true` is the only way to use `http`. Without it the
  `https` rule is unchanged.
- The host may be any host name, or an address. The rule is about
  where it points, not what it is called, so it holds for any way of
  deploying.
- **Allowed ranges are the operator's setting.** The defaults are
  loopback and the standard private ranges. `[agents] local_networks`
  adds the ranges a company's own network uses, such as the shared
  range `100.64.0.0/10`. Link-local addresses are never local, because
  that range holds cloud metadata services, and a range too wide to
  describe a private network is refused.
- An address written in the URL is judged at startup.
- A name is judged at each call, by looking up where it points at that
  moment. If every address is inside the allowed ranges, the gateway
  connects to those checked addresses and no others, so a second
  lookup cannot answer differently. Otherwise nothing is sent, and the
  audit trail records the refusal.
- A name with several addresses is tried one address at a time, in the
  order the lookup gave. The gateway moves on only when a connection
  cannot be made, which has sent nothing.
- `local = true` works with `https` too. The connection goes to the
  checked address, and the certificate is still checked against the
  name.
- Inboxes for handoffs follow the same rule with the same flag.
- **Settings, Agent permissions** shows such a server as "local, not
  encrypted". That label appears once, on the server row.

**Not changed.** Redirects stay off. Caller headers still never reach
the tool server. The key rule for `key_env` stays as it is.

---

## 2. A record of what each tool call did

**Today.** The audit trail records who called which tool and whether it
was delivered. It leaves out arguments and results on purpose. The
session timeline shows tool steps only when it can read them out of
model traffic (`tool_executions`), and that table has no place for a
result that came through the gateway.

**Problem.** "What did the agent send?" has no answer in the ledger.
For a team that works unattended, that is the main question.

**Design.** A new table, `gateway_tool_calls`, written by the gateway
itself. One row per `tools/call`, `resources/read` and `prompts/get`.

| Field | Meaning |
|---|---|
| `id`, `timestamp`, `latency_ms` | When and how long |
| `agent`, `token_id` | Who, from the verified credential |
| `issuer`, `attributes` | Who vouched for the caller, and the verified attributes it arrived with (section 3) |
| `server`, `tool`, `kind` | What was asked for |
| `session_id`, `run_id`, `user_id` | Which mission and which person, from the caller's headers |
| `arguments`, `result` | What went in and what came back |
| `outcome` | `sent`, `delivered`, `tool_error`, `failed`, `denied`, `stopped` |
| `reason` | Why a call did not go through, as a short code |
| `decided_by` | The policies that allowed or refused the call |
| `truncated` | True when a field was cut to fit the size limit |

Rules:

- **Attribution.** The caller sends `x-agenticledger-session-id`,
  `x-agenticledger-run-id` and `x-agenticledger-user-id` on its tool
  connection, the same headers it already sends on model calls. The
  user label is what lets user erasure find a person's records. They are labels supplied by the caller,
  exactly as trusted as they are on model calls. They place a call in
  the right mission's timeline. They are never used to decide whether
  a call is allowed. The agent name is never taken from a header. It
  comes from the credential.
- **Capture follows the existing settings.** At metadata-only capture,
  `arguments` and `result` stay empty. Redaction rules run on both
  before they are stored. A resource address is content: it is kept
  in `arguments` at full capture and nowhere at metadata-only capture.
  It never goes in the `tool` column or the audit trail.
- **Size.** Each field is stored up to 64 KB. Images and other binary
  parts are replaced with their size.
- **Order of writes.** The row is written as `sent` before the call
  goes out, then updated. If the update fails after the tool server
  answered, the agent still gets its answer and the failure is counted.
  This is the same rule model calls follow: admission can refuse, a
  storage fault after the fact cannot rewrite the answer.
- **The audit trail does not change.** It stays the tamper-evident
  record of who did what. The new table is the readable trace.
- **Stop.** A stopped run already refuses model calls. A gateway call
  that carries that run ID is refused too, with outcome `stopped`.

**One step, shown once.** A coding agent's model traffic already shows
"the model asked for tool X" and "here is the result". The gateway row
is the same event seen from the other side. The timeline joins them
within a session when the tool name and the arguments are the same,
taking the nearest in time. A joined step is shown once and marked
"gateway". A gateway row with no partner is shown alone. A
model-side step with no partner is shown as it is today. When the
match is not certain, both are shown. That includes metadata-only
capture, where there are no arguments to compare.

**Every home in the same pass.** The record ships to: the session
list, the session timeline, dashboard search, `GET /api/sessions/{id}/gateway-calls`,
`GET /api/gateway-calls`, session export and its integrity tag, the
MCP query server (a `get_tool_calls` tool), the OpenTelemetry export,
project scopes, retention and erasure. None of these is a follow-up.

Three things changed while building, each to avoid breaking what
exists:

- The records have their own endpoint. `GET /api/sessions/{id}/tools`
  keeps its current shape, which other programs read.
- The query server has a new tool. `get_session` and `search` keep
  their current shape.
- A session with no gateway records keeps the export integrity tag it
  always had.

A session that has gateway records and no model calls is a full
session: it is in the session list, counted in tool calls, and it has
a timeline, an export and search results.

**Known gap.** The search box inside the Traces page still searches
model calls only. The dashboard's main search (the command palette)
covers gateway records.

---

## 3. Entitlements: by role and by attribute

**Today.** Each agent identity has its own exact list of tools,
resources, prompts and handoff recipients, written in the ledger's
configuration (`AgentGateway.permits`). Anything not listed is
refused. The ledger issues the agent's credential itself.

**Problem.** Three things are missing.

- **Roles.** Five agents that may all read mail need the same list
  written five times.
- **Conditions.** A grant is all or nothing. "May send email" cannot
  be narrowed to "may send email to the owner's domain, for this
  mission only".
- **Identity from outside.** The ledger only knows agents it named
  itself. It cannot accept an agent that an identity service vouches
  for.

**How other gateways do it.** Four gateways that sit in front of tools
were read for this design: agentgateway, Amazon Bedrock AgentCore
Gateway, Kong AI Gateway and Red Hat's MCP gateway. They agree on the
shape:

- The caller arrives with a signed token from an identity service. The
  gateway checks it. The gateway does not invent identities.
- Roles and attributes are read from that token.
- Rules are written in an existing policy language: CEL, Cedar or Rego.
- No matching rule means refused. A rule that forbids beats a rule
  that permits.
- The list of tools an agent is shown is filtered by the same rules.

This design follows that shape. It does not invent a rule format.

### Who is asking

The gateway accepts two kinds of credential. Both end up as the same
thing: a verified caller with an ID, roles and attributes.

**A token from an identity service.** The ledger is told which
services it trusts:

```toml
[agents.issuers.team]
issuer = "https://identity.example.org"
audience = "https://ledger.example.org/agents"
keys_url = "https://identity.example.org/.well-known/jwks.json"
# keys_file = "/etc/agenticledger/team-keys.json"
```

- The token is a signed JWT. The ledger checks the signature, the
  issuer, the expiry, and that the token was made for this gateway. A
  token made for anyone else is refused.
- Three signing methods are accepted: RS256, ES256 and EdDSA. Any
  other is refused by name. The dashboard sign-in accepts RS256 only
  today. Identity services for agents often sign with the other two.
- `keys_file` reads the public keys from a local file. With it the
  ledger checks tokens with no outside call at all, which a deployment
  behind a locked-down network needs.
- The caller's ID is the token's subject. Its roles come from a
  `roles` claim. Every other claim on a configured list becomes an
  attribute.
- Tokens are expected to be short-lived. The ledger does not ask the
  identity service whether a token has been revoked.

**A credential the ledger issued.** Today's agent credentials stay,
for a single machine with no identity service. Issuing one accepts
roles and attributes:

`POST /api/agents/mission-sender/credentials` with
`{"hours": 24, "roles": ["mail-sender"], "attributes": {"environment": "prod", "run_id": "mission-41"}}`

They are stored with the credential and cannot be changed after.

**Never from a header.** A role or attribute is only ever read from a
signed token or from the ledger's own credential store. An agent can
write any header it likes, so a rule built on one would be a rule the
agent can talk its way past.

**The ledger's own credential to the tool server is unchanged.** The
caller's token is never passed on.

### The rules

Rules are written in Cedar, an open policy language that Amazon
Bedrock AgentCore Gateway uses for the same job. The ledger evaluates them itself, in process, with
the `cedarpy` library. No separate policy service is needed.

```toml
[agents]
policy_file = "/etc/agenticledger/agents.cedar"
policy_mode = "enforce"
```

A rule names who, what action, and which tool, with an optional
condition. The three rules below were run through `cedarpy` 4.12.3
and decide as described.

```cedar
// Anyone with the drafter role may read and draft mail.
@id("drafters-read-and-draft")
permit (
  principal in Ledger::Role::"mail-drafter",
  action == Ledger::Action::"call_tool",
  resource in Ledger::Server::"mail"
) when { ["read", "draft"].contains(resource.name) };

// The sender role may send, for production missions,
// to the owner's domain.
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
- **What a rule can read.** The caller: its ID, roles and attributes.
  The tool: its server and name. The call: its arguments. Nothing
  else.
- **Four actions.** Call a tool, read a resource, get a prompt, send a
  handoff. These are the four things a grant covers today.
- **An error refuses.** When a rule cannot be evaluated, for example
  it reads an argument the call did not send, Cedar skips that rule
  and decides with the rest. A skipped forbid rule forbids nothing. So
  the ledger refuses any call whose evaluation reported an error, and
  records the error. A permit alone is not enough.
- **Checked at startup.** A policy file that does not parse stops the
  ledger from starting, the way invalid settings do today. So does a
  rule that names a role, server or tool the configuration does not
  have. Caller attributes are checked against a schema the ledger
  writes. Arguments are not: see "Known limits".
- **Cost.** About 0.16 milliseconds for each decision on a laptop (0.04 as built, with the file parsed once),
  before any tuning.

### How a call's arguments reach the rules

Arguments are whatever JSON the agent sent. Cedar is stricter than
JSON, so the ledger prepares them. The tool server always receives the
arguments exactly as sent. Only the copy shown to the rules changes.

- **An empty value is left out.** Cedar has no empty value and refuses
  the whole request when it meets one. A rule sees that argument as
  missing.
- **A fractional number is shown as text.** Cedar has whole numbers
  only.
- **A name that starts with two underscores refuses the call.** Cedar
  reads such names as instructions to build its own kinds of value.
  An agent must not be able to hand the rules anything but plain data.

### Known limits

- **Rules cannot loop over a list.** "This one recipient matches
  `*@example.org`" works. "Every recipient in this list matches" has
  no way to be written. What does work for a list is a fixed set:
  every recipient must be one of these named addresses. A rule that
  expects one address and receives a list reports an error, and the
  call is refused.
- **Arguments are not checked at startup.** A rule that misspells an
  argument name passes startup and then never permits. It fails safe,
  and log-only mode shows it as an error on the first matching call.
  Checking arguments properly needs each tool's own description of its
  inputs, which is how Amazon does it. That can follow.

### One source of policy

Today's lists in the configuration file and a Cedar policy file are two
places to say the same thing. They must not both be in force.

- With no `policy_file`, the lists in the configuration file decide,
  exactly as today. Nothing changes for an existing installation.
- With a `policy_file`, the policy file decides. Lists left in the
  configuration file stop startup, with a message saying which to
  remove.
- `agenticledger agents export-policy` writes the Cedar rules that
  match the current lists, so moving over is one command and a review.

### Trying rules before they bite

`policy_mode = "log_only"` evaluates the policy file and records what
it would have decided, while the configuration lists go on deciding.
Every call where the two disagree is written to the audit trail. When the
list of disagreements is empty or understood, switch to `enforce` and
remove the lists.

This is the one case where both sources are present, and only one of
them is ever in force.

### What the caller and the operator see

- **A refusal** reaches the agent as "Access denied", as it does
  today. It does not name the rule, so an agent cannot probe the
  policy.
- **The audit trail** records each decision with the names of the
  rules that decided it. Argument values stay out of it.
- **Tool lists.** An agent is shown a tool unless the rules refuse it
  whatever the arguments are. Cedar can answer that question directly:
  asked with the arguments left unknown, it says "refused" or "depends
  on the arguments". Tested: the sender is shown `mail/send`, and
  nobody is shown `mail/delete`.
- **Check permission**, in Settings, Agent permissions, takes a
  caller's roles and attributes and sample arguments. It answers
  allowed or refused, and names the rules that decided it. Nothing is
  sent.
- **The agent's page** shows where its identity comes from, its roles
  and attributes, and the tools the rules give it.

### As built

Step C was built on 2026-12-26. The guide is
`docs/agent-governance.md`, "Entitlements by role and attribute". It
follows the design above except where listed here.

- **Checks at startup are the ledger's own, not a Cedar schema.** A
  Cedar schema cannot describe arguments of any shape, so a schema
  would reject every rule that reads `context.arguments`. The ledger
  walks each rule instead and checks every role, server, agent,
  action and caller attribute it names. Mistakes in types, such as
  comparing a text attribute with a number, are not caught at startup.
  Such a rule does not match, or reports an error and refuses.
- **Tool names are not checked at startup.** The configuration has no
  list of each server's tools once the lists are removed. A rule may
  name a tool that does not exist, as long as its server is
  configured.
- **Every rule must carry a name**, written `@id("name")`. Without
  names, Cedar numbers rules by position, and the audit trail would
  point at the wrong rule after an edit.
- **A caller from an identity service is written with its issuer**:
  `Ledger::Agent::"team:workflow-7"`. A token whose subject matches a
  configured identity's name can never pass for that identity, in
  rules, inboxes or handoffs.
- **Two attributes are always present** on a caller: `issuer` and
  `name`. Declared attributes have a type: `string`, `number`,
  `boolean` or `strings`.
- **The list of what a caller is shown** asks the rules with the
  arguments unknown, as designed. Whether a caller may open a server
  at all asks them with the tool unknown too, and then counts only the
  permit rules that name that server, one of its tools, or no server
  at all. A rule the caller's own roles and attributes have already
  ruled out does not count. A caller with nothing on a server gets
  HTTP 403 there.
- **A tool or prompt name the record cannot carry is refused.** Names
  are 1 to 128 letters, digits, dots, underscores and hyphens.
- **Resource templates are not available with a policy file.** They
  are built from exact resource grants, which the lists held.
- **A queued handoff is checked when it is sent.** With the lists, it
  is checked again when claimed. With a policy file the sender's roles
  and attributes are not known at claim time.
- **The agent's page does not list the tools the rules give it.** That
  would need the ledger to ask each tool server on its own initiative.
  The page lists the rules by name, and the permission check answers
  for one caller and one target.
- **The policy library is an optional install**, `agentic-ledger[policy]`,
  as the PostgreSQL and telemetry libraries are.
- **Added:** `agenticledger agents check-policy`, the endpoint
  `POST /api/agents/check`, the `roles_claim` setting with nested
  claim names, keys from a file that can be replaced without a
  restart, and the refusal reasons `forbidden`, `policy_error` and
  `unsafe_arguments` in the record.
- **Not built:** a limit on token lifetime, and a setting that limits
  which roles an issuer may hand out. A forbid rule on
  `principal.issuer` does the second today.

### Approval by a person

The ledger does not approve tool calls and does not wait for anyone.
A system that needs a person's yes arranges it with entitlements:

- The agent that writes has a role that may draft and may not send.
- The identity that sends is one the agent does not have. The
  workflow obtains it only after the person has agreed, as a
  short-lived credential that names the mission.
- The ledger refuses the first and permits the second. Both are in the
  record, under their own identities.

The link between "what the person agreed to" and "what was sent" is
kept by the calling system. The ledger shows what was sent, by which
identity, under which rules.

---

## 4. Sessions that last, and longer calls

**Today.** Each call opens a session with the tool server, makes one
request and closes it (`Delivery.mcp`). Every call is cut at 30
seconds. The gateway does not give the client a session of its own.

**Problem.** A browser tool keeps its browser inside the session. Close
the session and the page is gone. Some tool calls also run longer than
30 seconds.

**Design.** A server entry may opt in:

```toml
[agents.servers.browser]
url = "http://browser:8931/mcp"
local = true
sessions = true
session_minutes = 15
timeout_seconds = 120
```

- With `sessions = true` the gateway gives the client its own session
  ID when it initializes. Behind that ID the gateway keeps one open
  session with the tool server. Later calls with the same ID reuse it.
- The two IDs are different values. The tool server's ID is never
  shown to the client, and the client's is never sent to the tool
  server. That rule exists today and stays.
- A session belongs to one credential. Another agent presenting the
  same ID is refused.
- A session ends when the client closes it, after `session_minutes`
  with no calls, when the credential is revoked or expires, or when a
  stop is switched on. Each agent may hold a small number at once
  (proposed 8).
- Every call inside a session is still checked against the policy and
  the stop, one by one. A session saves no checks.
- If the tool server has dropped its side, the gateway tells the client
  the session is gone and the client starts a new one. The gateway
  never repeats a tool call by itself.
- Sessions live in the memory of one process. After a restart or a
  failover they are gone and clients start again. The documents already
  place agent traffic on one designated instance.
- `timeout_seconds` may be set from 1 to 600 for each server. The
  default stays 30.

Servers without `sessions = true` behave exactly as they do today.

### As built

Step D follows the design above. These points were settled while
building it.

- **The tool server's session opens with the first call**, not when
  the client initializes. Starting a session sends nothing, so it
  needs no time limit and no network check of its own. The first call
  carries the handshake inside its own time limit, as every call does
  today.
- **Who owns a session.** For a credential the ledger issued: that one
  credential. For a caller an identity service vouches for: its issuer
  and subject, because such tokens are replaced as they run out and a
  browser must outlive one token. Every call is still decided with
  what that call's own token carries.
- **A wrong ID and a missing session get the same answer**, HTTP 404,
  so an ID cannot be probed. A request with no ID at all gets HTTP 400
  with the remedy.
- **Calls in one session take turns.** A second call waits for the
  first inside its own time limit.
- **An ending never cuts a call that is running.** The session is
  taken away at once, the running call finishes, and then the tool
  server is told.
- **Endings are found by looking every five seconds**: unused too
  long, credential revoked or expired, stop all calls switched on.
  A call with a revoked credential or during a stop is still refused
  at once by its own check. A stopped run does not end a session,
  because a session is not tied to a run. Calls for that run are
  refused one by one.
- **An operator can close one session** from Settings, Agent
  permissions, or with `DELETE /api/agents/sessions/{ref}`. Not in the
  design. It is the narrow tool beside stop all calls.
- **The limit is a setting**, `sessions_per_agent`, 1 to 64, default
  8. The ledger holds at most 1,024 in all.
- **A short reference stands in for both IDs** in the record
  (`tool_session`), the audit trail, the dashboard, the report and the
  telemetry span. It opens nothing.
- **Two new reasons on the record**: `session_ended` (nothing was
  sent) and `session_lost` (the tool server had dropped it, the call
  did not run).
- **A call that fails for another reason leaves the session open.**
  A timeout does not prove the browser is gone. The agent decides.
- **A `ping` does not keep a session alive.** Neither does a refused
  call. Only a request passed on to the tool server does.

Known limits:

- The tool server cannot push anything to the client. Standing
  streams and server-initiated requests stay unsupported, in a session
  or out of one.
- Several ledger processes do not share sessions. A request that
  lands on another process is told the session is gone.
- Looking every five seconds means a revoked credential's browser can
  stay open up to about five seconds longer, unused.

---

## Left out on purpose

- **Tool servers that only speak over standard input.** Wrap them in a
  small HTTP bridge next to the tool. The gateway stays HTTP only.
- **Subscriptions, standing streams and requests started by the
  server.** Still unsupported.
- **Budgets and rate limits for tool calls.** Tool calls have no price.
  The record in section 2 is what a later limit would count.
- **Holding a call and sending it later.** See "What the gateway is,
  and is not". The existing approval queue for model requests is
  unchanged by this design.
- **A separate policy service.** The rules are evaluated inside the
  ledger. Sending each decision to an outside service, as some
  gateways do, can follow if a deployment asks for it.
- **Asking an identity service whether a token was revoked.** Short
  token lifetimes cover this for now.
- **Proof that the caller holds a private key**, beyond presenting a
  token. It makes a stolen token useless and is worth adding once an
  identity service that supports it is in use.
- **A narrower role for issuing the ledger's own credentials.** Issuing
  one for each mission needs the administrator today.
- **Changing permissions without a restart, and credentials that last
  longer than 30 days.** Both will matter for an always-on team. They
  are separate pieces of work.
- **Anything on the model side**: several providers in one ledger, the
  ledger holding provider keys, a spending ceiling for each mission.

---

## Build order

Each step is finished when its check passes on the real machine. Both
SQLite and PostgreSQL run the full test suite at every step.

| Step | Build | Check |
|---|---|---|
| A | Local servers (section 1) and the timeout setting | A tool server at a plain `http` address on the private network answers through the gateway. A name that points to a public address sends nothing |
| B | The record (section 2), in every home | The draft call shows in the mission timeline with its arguments and result, once |
| C | Tokens from an identity service, roles and attributes, Cedar rules, log-only mode and the permission check (section 3) | Scenario steps 2 to 6: the drafter is refused, the mission's sender is permitted, a send outside the owner's domain is refused, a credential for another mission is refused, and a token made for a different gateway is refused |
| D | Sessions (section 4) | Scenario step 7: open a page, click, read, with one browser |

A, B and C are what an email chore needs. D is what a browser chore
needs and can follow.

A and B alone are enough for a first email chore with two plain
identities, one that drafts and one that sends, using today's lists.
C is what makes the sender narrow enough to trust.

C is the largest step and can be built in two halves: rules, roles
and attributes on the ledger's own credentials first, then tokens from
an identity service.

---

## Decisions

**Decided**

- **The ledger is a gateway.** It allows or refuses by entitlement,
  passes the call through and records it. It does not hold a call or
  send one later. Waiting for a person belongs to the calling system.
  Decided 2026-12-25. This replaces an earlier draft in which the
  ledger held calls for approval.

- **Follow how gateways already work.** Identity may come from a
  signed token, roles and attributes are read from verified
  credentials only, rules use an existing policy language, refusal is
  the default and forbid wins. Decided 2026-12-25, after reading four
  existing gateways.

**Six choices, each built as proposed**

1. **Local servers.** Any name or address, as long as it points
   inside the allowed ranges at the moment of the call. Built this way
   in step A.
2. **Record size.** 64 KB for each of arguments and result, with
   binary parts replaced by a placeholder. Built this way in step B.
3. **Cedar.** Built this way in step C. It is an existing, open policy language made for this job. The other
   choices are CEL, which can loop over a list and is less structured,
   and Rego, which usually means running a separate service. `cedarpy`
   is a community library built on the official engine. It is not
   supported by Amazon. It ships ready-made builds for Linux, Windows
   and Mac on the Python versions the ledger supports.
4. **One source of policy.** Lists or a policy file, never both in
   force. Built this way in step C.
5. **Keep the ledger's own credentials.** Built this way in step C. For a single machine with no
   identity service. The other choice is to require a token from an
   identity service always.
6. **Order.** A, B, C first and D after. Built in this order.

## Checked on 2026-12-25

Run in a throwaway environment with `cedarpy` 4.12.3 on Python 3.13.

| Question | Result |
|---|---|
| Does the library install where the ledger runs? | Ready-made builds exist for Linux (both chip types), Windows and Mac, for Python 3.10 and 3.13. Installed and run on a Mac only |
| Do roles, attributes, patterns and forbid work as the design says? | Yes. Thirteen cases run, including "forbid wins" |
| Does a decision name the rules behind it? | Yes |
| What happens with an empty value or a fractional number in the arguments? | The whole request is refused by Cedar. Hence the preparation rules |
| Can a rule require every item of a list to match a pattern? | No |
| Can the tool list be filtered when rules depend on arguments? | Yes, by asking with the arguments unknown |
| Do coding agents send custom headers to a tool server? | Codex CLI documents `http_headers`. Claude Code has a `headers` setting for HTTP tool servers. Both were later run against the gateway, and both send them (see step D below) |

## Checked on 2026-12-26

Step C, on a real ledger with a small mail tool server on the same
machine. Tokens were signed by a script standing in for an identity
service, with an ES256 key read from a local key file. No identity
service product was run.

| Check | Result |
|---|---|
| The drafter drafts | Delivered, decided by the drafter rule |
| The drafter tries to send | Refused. Nothing reached the tool server |
| The mission's sender, with a token from the identity service, sends to the owner's domain | Delivered, decided by the sender rule |
| The same token sends to an address outside the owner's domain | Refused |
| A token for another mission | Refused |
| A token made for a different gateway | Turned away before any rule is asked |
| The sender tries to delete | Refused by the forbid rule |
| A credential the ledger issued, with the same role and attributes | Delivered |
| An argument name that starts with two underscores | Refused |
| What each caller is shown | The drafter sees read and draft. The sender sees send. Nobody sees delete |
| Speed of one decision | About 0.04 milliseconds on a laptop, with the policy file parsed once |
| A library build for each supported Python | Found for 3.10, 3.11, 3.12 and 3.13 on Linux. Installed and run on a Mac with 3.12 and 3.13 only |

Step D, on a real ledger with a small tool server on the same machine
that drives a real Chromium, one page for each session. The server
around the browser was a script, not a browser tool product. The
client was `curl`, not an agent's own MCP client.

| Check | Result |
|---|---|
| Open a page, click twice, read, in one session | The page read "Pressed 2 times". One handshake with the tool server for four calls |
| A call with no session ID | HTTP 400 with the remedy |
| Another agent presents the session ID | HTTP 404. Nothing reached the tool server |
| A tool with no grant, called inside the session | Refused. Nothing reached the tool server |
| A call that takes 40 seconds, on a server set to 60 | Delivered after 40 seconds |
| The session sits unused past `session_minutes` | Ended. The tool server was told and closed its page |
| The old ID afterwards | HTTP 404. A new session got a fresh page, "Pressed 0 times" |
| The credential is revoked | The next call is refused at once. The session ended within seconds |
| An operator closes a session in the dashboard | The tool server was told and closed its page |
| Either session ID in the tool server's log, the ledger's log or the audit trail | Not found |
| Shown in the dashboard | Open sessions in Agent permissions. The session reference on each timeline step and in the report |

Step D again, with a browser tool product: the Playwright MCP server
(`@playwright/mcp` 0.0.88) on the same machine, started with `--port`,
`--headless` and `--isolated`, driving Chromium. The client was a
short script speaking the MCP HTTP transport, not an agent's own MCP
client.

| Check | Result |
|---|---|
| Does it speak the protocol version the gateway asks for, with a session ID? | Yes |
| What the agent is shown | Its three granted tools, out of the server's full list |
| Navigate, snapshot, click twice, snapshot, in one session | The page read "Pressed 2 times" |
| A wrong argument name for the click tool | The server's own complaint came back as a tool error, unchanged, and the session stayed open |
| Another agent presents the session ID | HTTP 404 |
| `browser_close`, which the agent has no grant for, inside the session | Refused |
| A second agent's own session | A different, blank browser |
| Sessions unused past `session_minutes` | Ended. The server had no browser process left |
| The client closes its session | HTTP 204, and the browser was closed |
| Either session ID in the server's log, the ledger's log or the audit trail | Not found |

Step D once more, on 2026-12-27, with an agent's own MCP client:
Claude Code 2.1.339, run with `claude -p`, pointed at the gateway as an
HTTP MCP server with an agent credential and the session and run
headers set. The same Playwright MCP server stood behind the gateway.

| Check | Result |
|---|---|
| Does Claude Code connect, and send the session ID with each request? | Yes. It first tries a newer protocol version, gets HTTP 400, then starts the usual way |
| What Claude Code is shown | Its three granted tools |
| Open the page, snapshot, click twice, snapshot | The page read "Pressed 2 times", all in one session |
| The session and run headers on the record | Every call carried them, and the session reference |
| Does Claude Code close its session when it exits? | No. The session ended as unused after `session_minutes`, and the browser was closed |
| The session ends while Claude Code is still working | The next call got HTTP 404 and is on the record as `session_ended`. Claude Code started a new session by itself and sent the call again |
| What the model saw after that | A blank browser and no error. The earlier click was gone |
| Sessions Claude Code opened while starting again | Three, of which it used two. All ended as unused. Each counts toward `sessions_per_agent` until then |

Two things follow. A client that never closes its sessions leans on
`session_minutes`, so a short value frees browsers sooner. And an agent
whose session ended is not told so by Claude Code: it finds an empty
browser. The record says `session_ended`, so an operator can tell.

The same day, with Codex CLI 0.180.0-alpha.5.1 (`codex exec`) as the
client. The gateway was given as `mcp_servers.browser.url`, the agent
credential through `bearer_token_env_var`, and the session and run
headers through `http_headers`.

| Check | Result |
|---|---|
| Does Codex connect, and send the session ID with each request? | Yes |
| What Codex is shown | Its three granted tools |
| Open the page, snapshot, click twice, snapshot | The page read "Pressed 2 times", all in one session |
| The session and run headers on the record | Every call carried them, and the session reference |
| Does Codex close its session when it exits? | Yes. HTTP 204, and the browser was closed |
| The session ends while Codex is still working | The next call got HTTP 404 and is on the record as `session_ended`. Codex started one new session by itself and sent the call again |
| What the model saw after that | A blank browser and no error. The earlier click was gone |

Codex will not call a tool server's tools in `codex exec` until it is
told to approve them, here with
`mcp_servers.browser.default_tools_approval_mode = "approve"`. That is
Codex's own setting and has nothing to do with the gateway's rules.

Both clients hide an ended session from the model. Neither was told by
the gateway to do so: the MCP transport asks a client to start a new
session after HTTP 404.

A refused call inside a kept session, with both clients, the same
day. The rules allowed the agent to open pages, read them and click,
and a forbid rule named `no-admin-pages` refused `browser_navigate`
when the address contained "admin". So the tool was on the agent's
list, and one call to it was refused for its argument. Each client
opened the order page, clicked once, tried the admin page, then took a
snapshot.

| Check | Claude Code | Codex CLI |
|---|---|---|
| What the model was told | "Access denied." as a tool error | "Mcp error: -32003: Access denied." |
| Did it send the call again? | No | No |
| The next call, in the same session | The order page, still "Pressed 1 times" | The same |
| On the record | `denied`, reason `forbidden`, with the session reference | The same |
| In the audit trail | `agent_tool_denied`, rule `no-admin-pages` | The same |
| Did the admin page receive a request? | No | No |

The model is told the call was refused, not which rule refused it. The
rule's name is in the record and the audit trail, for the operator.

Step C again, on 2026-12-27, with an identity service product:
Keycloak 26.4 on the same machine. A realm with two roles and five
machine clients, each fetching its own token with the client
credentials grant. Tokens were RS256 and lived 90 seconds. The ledger
read Keycloak's keys from its key address (`keys_url`) and its roles
from `realm_access.roles`. An audience mapper and a fixed `environment`
claim were added in Keycloak. The tool server was the Playwright MCP
server, with kept sessions. The client was a script.

| Check | Result |
|---|---|
| A token with the role, `environment` "prod" and the gateway's audience | Accepted. Shown the two tools the rule permits, and it used them |
| How the caller is named | By Keycloak's subject, with issuer `keycloak`, in the record and the audit trail |
| Roles Keycloak adds by itself, and one the configuration does not declare | Ignored. The record lists only `browser-user` |
| A tool no rule permits, and an address a forbid rule names | Refused, and the forbid rule is named in the record |
| A second token for the same caller, in the session the first one opened | Accepted |
| Another permitted caller presents that session ID | HTTP 404. Its own session was a different browser |
| A client with no role | HTTP 403 at the server |
| A client whose token was not made for this gateway | HTTP 403 |
| The good token with its subject changed | HTTP 403 |
| A token from another realm of the same Keycloak | HTTP 403 |
| A token past its expiry and the 30 seconds forgiven | HTTP 403. A fresh token carried on in the same session |
| Keycloak given a new signing key | A token signed with it was refused at first, then accepted once the ledger asked for keys again, within a minute |
| Keycloak stopped | A token still in date was accepted, on the keys already fetched |
| Any token in the audit trail, the record, the ledger's log or the tool server's log | Not found |

In that run a client with the role but `environment` "staging" was
let in at the server, could open a session, and was shown no tools and
could call none. That was corrected afterwards: what the caller's own
attributes settle is now settled at the server, and such a caller gets
HTTP 403 there. The correction is covered by unit tests, and the run
against Keycloak was repeated with it: the same client got HTTP 403.

## Checked on 2026-12-27

A review before release changed six things. Each has unit tests, and
the checks below were run again afterwards.

- **The limit on sessions is each agent's**, across all its
  credentials. It was counted for each credential, so an agent with
  three credentials could hold three times the limit. A session still
  belongs to the one credential that opened it.
- **A caller from an identity service is written with its issuer**,
  `keycloak:<subject>`, in the record, the audit trail, the session
  list and `GET /agents/me`, as it already was in rules. The table
  above shows the earlier form, the bare subject. Two services can
  hand out the same subject, and a bare subject can equal a local
  agent's name.
- **Only a call passed on to the tool server counts as use.** A ping or
  a refused call no longer keeps a session open.
- **The tool server is told of an ending before the ending is
  written down**, so a caller that goes away mid-request cannot leave
  the tool server's side open. A handshake that broke after the tool
  server gave a session ID is dropped there before a new one starts.
- **One word for one state.** A refused call reads "denied" in the
  timeline, in search and in the permission check. `GET /agents/me`
  reports the mode as `policy_mode`, so `decided_by` only ever means
  the rules behind one decision.
- **`agenticledger agents check-policy` runs where the tool server
  secrets are not kept**, such as a build machine, and says which
  secrets it could not check.

| Check | Result |
|---|---|
| The whole test suite on Python 3.10 with PostgreSQL 16, against the installed package, as CI runs it | 2134 passed |
| The ledger's Docker image built from this code, `linux/arm64` | The policy library loads and a policy file is evaluated, as the unprivileged user |
| Claude Code and Codex CLI, a refused call inside a kept session, repeated | As on 2026-12-26: both told "Access denied", no retry, the same session went on, the admin page was never requested |
| The session Claude Code left open | Ended by the ledger as unused after `session_minutes`, and the tool server was told |

## Not yet checked

- The ledger's Docker image on `linux/amd64` with a policy file. CI
  builds both, and the library publishes a build for it.

- An agent client other than Claude Code and Codex CLI holding a kept
  session through the gateway.

- A token from Microsoft Entra or another hosted identity service, and
  keys read over `https` from another machine.

- The policy library on Windows, and under load.
