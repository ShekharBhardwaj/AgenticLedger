# Changelog

All notable changes to Agentic Ledger are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.19.0] - 2026-12-31

### Joining without a company sign-in

- An administrator invites a person with a link that works once, for a role
  and, if wanted, some projects. **New by default** when
  `AGENTICLEDGER_API_KEY` is set and no identity provider is. Turn it off
  with `AGENTICLEDGER_INVITES=off`.
- People can sign in with their own Google or GitHub account
  (`AGENTICLEDGER_GOOGLE_CLIENT_ID`, `AGENTICLEDGER_GITHUB_CLIENT_ID`). An
  account without an invite is refused, on a page that says which account
  was used, what to do next, and how to pick another.
- `POST /api/people/{id}/access` changes what an invited person may do.

### Tool clients that sign in

- With `people` on an agent, a person connects Claude Code or another
  program on their computer to `/agents/mcp` by signing in through the
  browser. No credential to paste. It lasts 30 days and ends at once when
  it is revoked, the person is removed, or `people` no longer names them.

### Backups that prove themselves

- `agenticledger backup` copies a SQLite ledger to one file, also while it
  runs, and proves that it restores with every record before it says so.
  `--check` repeats the proof later.
- `agenticledger restore` checks a backup before it is put in place and keeps
  the database it replaces. People removed, keys ended and records erased
  since the backup stay that way.

### Tool settings without a restart

- Changes to `[agents]` and the rules file can be looked at and applied
  from Settings, or with `POST /api/agents/reload`. Running calls finish
  under the earlier settings.

### People and their keys

- A key can belong to a person: `person_id` on a team card or an agent
  credential. Calls made with it are recorded under that person, whatever
  user the caller writes. New fields `person_id` and `user_label` on model
  calls and tool calls. Keys without an owner work as before.
- `AGENTICLEDGER_PERSONAL_KEYS=on` lets signed-in people make keys for
  their own agents (`/api/me/keys`). Off by default.
- `POST /api/people/{id}/remove` ends a person's sign-ins and all their
  keys at once and refuses a new sign-in. `/restore` lets them back in.
- `AGENTICLEDGER_MEMBERS_SEE=own` shows members only the work done with
  their own keys, plus their projects. The default is unchanged.
- Two people whose agents share a system prompt no longer end up in one
  inferred run, when each uses their own key.
- Settings has a People and keys page for all of this. Members without
  admin rights can open it and see only their own keys.

### Tool gateway

- Runs tool servers that are programs (`command`, `env`, `cwd`), one
  process for each agent, without the ledger's own keys.
- Makes tools from an OpenAPI 3.0 or 3.1 file (`openapi`).
- `POST /agents/mcp` offers every tool an agent may use at one address.
  A server that is down is named and the others still work.
- With the header `x-agenticledger-tools: search`, that address offers two
  tools, `find_tools` and `call_tool`, in place of a long list.
- Remembers each tool's definition. A change is audited and shown, and
  with `pin_tools = "block"` held back until an operator accepts it.
  **New by default:** `pin_tools` is `"warn"`, which only reports.
- `[[agents.limits]]`: calls per minute, hour or day, and repeats of the
  same call. Shared by replicas.
- `x-agenticledger-rehearse` answers tool calls from an earlier session's
  record without running the tool. New outcome `rehearsed`.
- `key_header` for tool servers whose key is not a bearer credential.
- Clients that speak MCP 2025-11-25 are answered in that version.
- Connections to tool servers are kept and used again.
- `agenticledger agents import` turns existing MCP settings into
  `[agents]` settings without printing secrets.

### Guardrails

- `[guardrails]` replaces secrets in outgoing model calls with stand-ins
  and puts them back in answers, streamed ones and tool calls included.
  It also covers what tool servers answer. Off until configured.

### Managed endpoint

- Tool calls on routes with `tools = true`, on every provider.
- `stream: true` is accepted. The stream is sent after the whole answer
  passed the output rules.
- `provider = "compatible"` for any service that speaks OpenAI chat
  completions over https.
- OpenAI models get `max_completion_tokens`, which its newer models need.
- Newer models that refuse a temperature, or tools beside reasoning, are
  asked again without it. The app got HTTP 502 before.

### Fixed

- A call through the tool gateway shows once in the timeline when the
  agent respells the tool's name, as Codex does (`get-sum` becomes
  `get_sum`). It showed twice.

### Upgrading from 0.18.0

- Nothing to run. Three tables and a few columns are added at the first
  start, and existing records are not changed. 0.18.0 can still open the
  ledger afterwards.
- Two new defaults. `pin_tools = "warn"` reports a changed tool and stops
  nothing. Administrators can make invites when `AGENTICLEDGER_API_KEY` is
  set and no identity provider is. Nobody gets in without one, and
  `AGENTICLEDGER_INVITES=off` turns it off.
- Everything else here is off or unused until you configure or call it.

## [0.18.0] - 2026-12-28

### Sessions that last, for tool servers that need them

- A tool server can keep one session open between calls. A browser
  tool keeps its browser that way: open a page, click, read, with one
  browser. Set `sessions = true` on the server, and `session_minutes`
  (1 to 1440, default 15) for how long it may sit unused.
- The agent's MCP client gets a session ID of the gateway's own from
  `initialize` and sends it back with each request. The tool server's
  ID never leaves the gateway.
- A session saves no checks. Every call in it is still decided,
  checked against the stops, audited and recorded, one by one.
- A session belongs to the credential that started it. It ends when
  the client closes it, when it sits unused, when its ledger
  credential is revoked or expires, when stop all calls is switched
  on, or when an operator closes it.
- If a session is gone the agent gets HTTP 404 and starts a new one.
  The gateway never repeats a tool call by itself. On a server that
  keeps sessions, a request without the session ID gets HTTP 400.
- Each agent may hold 8 sessions at once, across all its credentials
  (`sessions_per_agent`, 1 to 64). One more gets HTTP 429.
- New endpoints: `DELETE /agents/mcp/{server}`, for a client to close
  its own session, and `DELETE /api/agents/sessions/{ref}`, for an
  operator to close one. `GET /api/agents` gains `sessions` and
  `sessions_per_agent`.
- **Settings → Agent permissions** lists open sessions and can close
  one. The timeline, the report, the record (`tool_session`) and the
  telemetry span name the session each call used.
- Sessions live in the memory of one ledger process. After a restart
  clients start again.
- Servers without `sessions = true` behave exactly as before.

### Entitlements for the tool gateway: roles, attributes and rules

- Access to tools can now be decided by rules in a policy file,
  written in [Cedar](https://www.cedarpolicy.com) and evaluated inside
  the ledger. A rule names who (a role or an agent), what action, and
  which tool or server, with an optional condition on the caller's
  attributes and the call's arguments. Nothing that permits means
  refused, and a rule that forbids always wins. Needs the new extra:
  `pip install 'agentic-ledger[policy]'`. The Docker image includes it.
- New settings under `[agents]`: `roles`, `attributes`, `policy_file`
  and `policy_mode` (`enforce` or `log_only`). With no `policy_file`
  the lists in the configuration decide exactly as before.
- Lists and a policy file are never both in force. In `enforce` mode,
  lists left in the configuration stop startup. In `log_only` mode the
  lists decide and each call the rules would have decided differently
  is written to the audit trail as `agent_policy_differs`.
- An agent credential can carry roles and attributes
  (`POST /api/agents/{id}/credentials` accepts `roles` and
  `attributes`). They are fixed for the life of the credential.
- The gateway accepts signed tokens (JWT) from identity services named
  under `[agents.issuers]`. It checks the signature (RS256, ES256 or
  EdDSA), the issuer, the expiry and the audience, from a local key
  file or the service's key address. Roles and attributes are read
  from the token's claims. It does not ask the service whether a token
  was revoked.
- A rule that cannot be evaluated refuses the call. An argument name
  that starts with two underscores refuses the call before the rules
  see it.
- Tool, resource and prompt lists are filtered by the same rules. A
  caller is let in at a server only when a rule could permit it
  something there. Anyone else gets HTTP 403 at the server.
- With a policy file, a tool or prompt whose name is not 1 to 128
  letters, digits, dots, underscores and hyphens is not shown and not
  delivered.
- The audit trail records the rule names behind each decision. The
  record of each tool call now fills `issuer`, `attributes` and
  `decided_by`, and gains the reasons `forbidden`, `policy_error` and
  `unsafe_arguments`. The timeline and the session report show them.
- New commands: `agenticledger agents export-policy` writes the rules
  that match the current lists, and `agenticledger agents check-policy`
  checks the settings and the policy file the way startup does. The
  check also runs where the tool server secrets are not kept, and
  lists the ones it could not check.
- A caller from an identity service is written as `issuer:subject`,
  for example `team:workflow-7`, in rules, the record, the audit trail
  and the dashboard.
- A tool server secret that is not set now stops startup with a
  message that names the variable.
- New endpoint `POST /api/agents/check`: would this caller, with these
  roles, attributes and arguments, be allowed? It names the rule and
  sends nothing. **Settings → Agent permissions** uses it, lists the
  rules and the trusted identity services, and issues credentials with
  roles and attributes.
- `GET /api/agents` gains `policy`, and `roles` and `attributes` on
  each credential. `GET /agents/me` gains `issuer`, `roles`,
  `attributes` and `policy_mode`. `GET /api/tokens` rows gain
  `entitlements`.

### A record of each tool call

- The tool gateway now records every tool call, resource read and
  prompt request: who made it, what went in, what came back and how it
  ended (`delivered`, `tool_error`, `failed`, `denied`, `stopped`),
  with a reason when it did not go through. Refused calls are recorded
  with what was attempted.
- The record follows the capture and redaction settings. At
  metadata-only capture no arguments or results are kept. Each value
  is kept up to 64 KB, and images, audio and file bodies are replaced
  with their size.
- A tool client can send `x-agenticledger-session-id`,
  `x-agenticledger-run-id` and `x-agenticledger-user-id` to file its
  calls under the right session. The labels never decide access.
- A run stopped from the dashboard now refuses gateway requests that
  carry its run ID, as it already refuses that run's model calls.
- The record is written before a call goes out. A call that cannot be
  recorded is not sent.
- It shows in the session list (a session known only from its tool
  calls is listed), the session timeline (one step for one event,
  marked "gateway" when the model traffic shows the same call),
  dashboard search, the session export and report (the integrity tag
  covers it), `GET /api/sessions/{id}/gateway-calls`,
  `GET /api/gateway-calls?q=`, the query server's new `get_tool_calls`
  tool, and the OpenTelemetry export.
- The record is kept in a new table, `gateway_tool_calls`, and agent
  credentials gain an `entitlements` column. Both are added at startup
  on SQLite and PostgreSQL. Nothing needs to be run by hand.
- Project scopes, session deletion, user erasure and retention cover
  the record. Deletion replies gain a `gateway_calls_deleted` count.
- New counters: `gateway_record_failures` on `/readyz` and
  `agenticledger_gateway_record_failures_total` on `/metrics`.
- The session export gains `gateway_tool_calls`,
  `session.gateway_tool_call_count` and `export.integrity_covers`. A
  session with no gateway records keeps the integrity tag it had.

### Tool servers next to the gateway

- A tool server or inbox can be reached by plain `http` when its entry
  says `local = true`. This is for a server on the same machine, the
  same container network or the same cluster. Every other destination
  still needs `https`.
- A local name is looked up at each call. The call goes out only when
  every address it points to is loopback or private, and the gateway
  connects to those checked addresses and no others, trying the next
  when one cannot be reached. Otherwise nothing is sent, the caller
  gets HTTP 502 and the audit trail records
  `agent_destination_refused`.
- New setting: `[agents] local_networks`, for networks that use ranges
  outside the standard private ones. Link-local addresses are never
  local.
- New setting for each tool server and inbox: `timeout_seconds`, from
  1 to 600. Before this every operation was cut at 30 seconds. The
  default stays 30.
- Settings, Agent permissions lists each tool server with how it is
  reached and its time limit. `GET /api/agents` returns the same list
  as `servers`, without addresses or keys.

### Long calls

- New setting: how long the ledger waits while a model server sends
  nothing. `AGENTICLEDGER_UPSTREAM_TIMEOUT`, `[proxy] upstream_timeout`,
  or Settings, in seconds. Before this the wait was fixed at 120 seconds,
  which cut off reasoning calls that think for longer before answering.
- The default is now 600 seconds, up from 120. A call that keeps sending
  data was never cut and still is not. Connecting to a server is limited
  to 120 seconds, or to the setting when it is lower. Managed gateway
  routes keep their own limit of 60 seconds a call.
- A call that fails because the server stayed silent says so in its
  record, with the seconds waited and the setting to raise. A streamed
  call that goes silent partway used to be recorded as the client
  hanging up. Its record now names the silence too.
- The value must be from 1 to 86400 seconds. Settings and
  `agenticledger config set` refuse anything else. A bad value that
  reaches startup another way is named on the error stream and the
  default is used.

### System prompts

- The system prompt of a call is now recorded in three more shapes that
  used to leave it empty: sent as a list of text parts, sent under the
  `developer` role that newer OpenAI models use, and placed inside the
  `input` list of a Responses API call. Sessions, the call anatomy,
  compare, export and the prompt-change check all read it.
- Calls already recorded show their prompt too. Their messages always
  held it, so the ledger reads it from there. The database is not
  rewritten. An export of such a session now includes the prompt, so
  its integrity tag differs from an export taken before.
- Naming an agent from its prompt reads the same shapes, so a call is
  named the same way when it arrives and when old records are looked
  over again. Agents that send their prompt in one of the new shapes
  may now get a name where they had none.
- Replaying an OpenAI call on an Anthropic model carries a `developer`
  prompt across. It used to be dropped. The replay's record states the
  prompt that was sent.
- The call anatomy shows a `developer` message as a system card.

### Tool steps in the timeline

- A tool step now shows its answer for OpenAI-style calls. The timeline
  looked for the tool id under one name only, so the "output" box was
  missing for every call that was not Anthropic-shaped. Existing traces show
  their answers too; nothing is rewritten.
- Tool answers sent through the OpenAI Responses API (`function_call_output`
  items) are now recorded. Before, they were not saved as tool results, so
  those traces had no tool steps. This applies to calls recorded from now on,
  and only when the client resends the conversation with each call.
- When a model server reuses one id for every tool call (for example
  `call_0`), the timeline keeps each run with its own answer. Before, the
  later runs disappeared.
- A tool answer with a malformed id no longer costs that call its place in
  the thread.

### Pairing

- "Pair a device" now gives the real reason when it fails. It used to
  say "Pairing needs dashboard access on this server" for every
  failure, including a ledger that had stopped answering.

## [0.17.0] - 2026-12-23

### Breaking: a native ledger now listens on this machine only

- `agenticledger start`, `agenticledger serve` and `python -m agenticledger.proxy`
  listen on `127.0.0.1` by default. Earlier versions listened on every network
  interface. After upgrading, agents on another machine, containers that reach
  the host over the Docker network (Docker on Linux) and a phone on the same
  wifi get "connection refused". The one upgrade step, if you need them back:

  ```bash
  agenticledger config set proxy.host 0.0.0.0
  agenticledger stop && agenticledger start
  ```

  `AGENTICLEDGER_HOST=0.0.0.0` does the same for one launch. The Docker image
  is unchanged. The startup line and `agenticledger start` say where the ledger
  is listening. See [where the ledger listens](docs/deployment.md#where-the-ledger-listens).
  This is a security hardening and ships without a deprecation period.
- `agenticledger share --wifi`, `GET /api/share` and the **Pair a device**
  button give no same-network link while the ledger listens on this machine
  only. They say so: the terminal and the API show the command above, the
  dashboard links to Settings. `agenticledger share` (the
  https tunnel) works as before. `/health` reports `local_only`.
- The same setting is on the dashboard: **Settings, Configuration, listening
  on** changes it and **Restart now** applies it. The Pair a device message
  links there. A ledger started with `AGENTICLEDGER_HOST` set in its
  environment keeps that value until it is started without it. The
  dashboard and `PUT /api/config` accept `127.0.0.1` and `0.0.0.0` only, so
  a restart cannot leave the ledger on an address it cannot use. Any other
  address is set in the config file or with `agenticledger config set`.

### Database

- The config file is chosen as before: `AGENTICLEDGER_CONFIG`, then
  `./agenticledger.toml`, then `~/.agenticledger/config.toml`. New: when that
  file sets no `db`, the `db` in `~/.agenticledger/config.toml` is used, so
  starting from a project folder no longer moves you to an empty database. A
  `db` in the project file or `AGENTICLEDGER_DSN` in the shell still wins.
- A relative SQLite path in a config file now belongs to that file's folder.
  A relative path in `AGENTICLEDGER_DSN` means the folder you run the command
  in. An existing database is never swapped without a word: if a database with
  that relative name already exists in the folder you start from, it stays in
  use and one note prints the `agenticledger config set proxy.db ...` command
  that makes the choice permanent. `agenticledger start` remembers the file it
  settled on in `~/.agenticledger/proxy.database`, so later commands from any
  folder open the same one.
- `agenticledger serve`, `python -m agenticledger.proxy` and `agenticledger mcp`
  with no database configured now default to `~/.agenticledger/agenticledger.db`,
  the file `agenticledger start` already used. They keep an existing
  `agenticledger.db` in the current folder when the home one does not exist
  yet or holds no records, and say so.
- After `agenticledger start` has settled on a file, a command run in a
  folder that holds another database of the same relative name says that
  this one is not in use and prints the command that settles it.
- `agenticledger mcp` follows the same rules as the proxy and accepts
  `--name <instance>`. `agenticledger start` prints one `database:` line, and
  `start`, `status`, `mcp` and the startup line all use the word "database".
- See [installation and storage](docs/deployment.md#installation-and-storage)
  before restarting an installation that used a relative path.

### Streamed usage and estimates

- A streamed chat completion reports token counts only when asked. When the
  client does not say either way, the ledger now asks for them
  (`stream_options.include_usage`) and keeps the extra usage event out of the
  client's stream. A client that sets `include_usage` itself gets its request
  sent exactly as written.
- If a server refuses the option, the call fails with that server's own
  answer. When the answer names the option, the call's record says so. Set
  `AGENTICLEDGER_STREAM_USAGE=off` there, which applies to the whole ledger. The ledger shows the token counts a server reports: where
  a server reports none for streamed calls, tokens and cost stay empty. See
  [docs/pricing.md](docs/pricing.md#streamed-calls-and-usage).
- New setting `AGENTICLEDGER_STREAM_USAGE` or `[proxy] stream_usage`: `on`
  (default), `keep` (ask, and relay the usage event too) or `off` (send every
  request as written).
- A streamed call whose client hangs up right after the closing event (the
  OpenAI SDK does) is no longer recorded as "partial: client disconnected"
  when the upstream had not closed its side yet. A client that leaves in the
  middle of an answer is still recorded as partial.
- When a successful call reports no usage and a budget or run ceiling applies,
  the ledger stores an estimate from the request and the text that came back,
  never more than the amount reserved for the call. It is kept apart from the
  recorded cost (`budget_estimate_usd`; `cost_usd` stays empty) and is always
  labelled as an estimate.
- Spend totals now mean recorded cost plus these estimates everywhere:
  budgets, run ceilings, the daily spend alert, reports, the dashboard, CSV,
  exports and MCP. Totals carry `estimated_cost_usd`, team rows carry
  `spent_today_estimated_usd`, `/api/reports.csv` has a new last column
  `estimated_cost_usd`, and `unpriced_calls` counts only calls with neither a
  cost nor an estimate. Messages that quote spend name the estimated part.
- An image, audio clip or file sent as base64 inside a request counts as 1,000
  tokens in the pre-call reservation and in the estimate, not by its length.
- Details in [pricing](docs/pricing.md#streamed-calls-and-usage).

### Pricing

- A price file or inline prices set in the config file's `[env]` section
  (`AGENTICLEDGER_PRICING_FILE`, `AGENTICLEDGER_PRICING`) are now used
  when the ledger runs in the foreground (`python -m agenticledger.proxy`).
  They were ignored there, because prices loaded before the config file was
  read. `agenticledger start` and a shell variable always worked.
- A model name takes a listed price only when what follows the listed name is
  a dated snapshot, a version stamp or `latest`. Any other ending (a new tier,
  a modality, a minor version) is recorded as unpriced instead of borrowing
  the shorter name's price. Examples that were priced before and are not now:
  `gpt-4o-audio-preview`, `o1-preview`, `gpt-4-32k`, a deployment name such as
  `gpt-4o-prod`, and OpenRouter variants such as `:free`. Give such a model a
  rate with `AGENTICLEDGER_PRICING`. See
  [how matching works](docs/pricing.md#how-matching-works).
- Many more names lose their price this way than the examples above. The
  common families: GPT-4 Turbo previews (`gpt-4-turbo-preview`,
  `gpt-4-0125-preview`), `gpt-3.5-turbo-16k`, Gemini preview and lite names
  (`gemini-2.5-pro-preview-05-06`, `gemini-2.0-flash-lite`,
  `gemini-1.5-flash-8b`), search, audio and transcribe variants, fine-tuned
  ids (`ft:gpt-4o-mini-...`), OpenRouter tags (`:beta`, `:thinking`, `:nitro`,
  `:extended`), a `[1m]` suffix, and Azure deployment names. Some of these
  had the right price before and now have none.
- While a budget applies, a call on a model with no price is not counted and
  is let through, unless you set `[budgets] unpriced = "refuse"`. A budget
  that used to stop these calls no longer does until you give the model a
  rate.
- The same rule applies to your own overrides: `my-model` no longer prices
  `my-model-large`. An override still covers a tag after a colon, such as
  `llama3.2:3b`.
- Corrected: `gpt-5.5` is $5 in and $30 out per million tokens (it was billed
  at the `gpt-5` rate), and `claude-opus-5-6` is $4 in and $20 out (it was
  billed at the `claude-opus-5` rate). `claude-sonnet-5-6` cache reads are
  $0.10.
- New entries: six Pro models (`gpt-5-pro`, `gpt-5.2-pro`, `gpt-5.4-pro`,
  `gpt-5.5-pro`, `o1-pro`, `o3-pro`), `gpt-5.1`, `gpt-5-codex`,
  `gpt-5.1-codex`, `gpt-5.1-codex-mini`, `gpt-5.1-codex-max`, `gpt-5.2-codex`,
  `gpt-5.3-codex`, `gpt-5-chat-latest`, `gpt-5.1-chat-latest`,
  `gpt-5.2-chat-latest`, `o3-deep-research`, `o4-mini-deep-research`,
  `claude-opus-4-0`, `claude-opus-4-1`, `claude-sonnet-4-0` and
  `claude-sonnet-4-6`.
- Also new, each with its own rate where it borrowed a shorter name's rate
  before: `gpt-5.2`, `gpt-5.4`, `gpt-5.4-mini`, `gpt-5.4-nano`,
  `claude-sonnet-5-5`, `claude-opus-5-5`, `claude-fable-5-1`,
  `claude-fable-5-2`, `claude-mythos-5-1`, `claude-mythos-5-2` and
  `gemini-3.1-pro-preview-customtools`.
- New entries for the models current agent tools send: `claude-haiku-5-5`
  (priced for prompts up to 100,000 tokens; larger prompts bill at 5 times
  that rate and are under-counted), `gpt-6.1-sol`, `gpt-6.1-terra`,
  `gpt-6.2-sol`, `gpt-6.2-astra`, `gpt-6.3-astra`, `gpt-5.6-sol`,
  `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-5.3-chat-latest`, `gemini-3.8-flash`,
  `gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`,
  `gemini-3.1-pro-preview` and `gemini-3-flash-preview`. The two Gemini Flash
  rows use the rate Google lists from January 1, 2027, which is twice what it
  bills until December 31, 2026.
- Corrected: `gpt-6-sol` cached input is $0.20 and `gpt-6-luna` cached input
  is $0.01 per million tokens (both were billed five times higher), and both
  now price cache writes.
- Unpriced because we found no rate on a provider page (the last four
  borrowed a price in 0.16.0 and lose it here):
  `gemini-3-pro-preview`, `gemini-3.5-flash`, `gemini-2.0-flash-lite`,
  `gemini-1.5-flash-8b`, `gpt-5.3-codex-spark` and `gpt-5-codex-mini`.
- Also unpriced, as in 0.16.0, and not added in this release:
  `gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen` and `gemini-helium`.
- `gemini-2.5-pro` now carries the `gemini-3.8-flash` rate. Google's model
  page says requests to it are served and billed as that model.
- Calls recorded before this release with no cost stay that way until you
  run `agenticledger pricing reprice`. The command now asks the port the
  ledger answers on. It asked port 8000 before, whatever the ledger used.
- A Claude model reached through an OpenAI-compatible gateway now uses Claude
  cache rates.
- Calls already recorded keep their stored cost.

### Local access and reverse proxies

- With no API key set, the dashboard is open only to a caller on the ledger's
  own machine that reaches it as `localhost`, a name ending in `.localhost`,
  a `127.x` address or `[::1]`, with no forwarding header. Anything else needs
  the pairing key. That now includes the same machine under another name
  (such as `mymac.local:8000`) and visitors relayed by a reverse proxy on the
  same machine that passes `Host` through or adds a forwarding header.
- Upgrade step for nginx: replace an earlier copy of our nginx block with the
  [current one](docs/deployment.md#reverse-proxy) before upgrading. The
  earlier block sent no `X-Forwarded-For`, and without it a visitor who sends
  `Host: localhost` is treated as a program on the ledger's own machine and
  gets the open dashboard. The block now uses `Host $http_host`: with
  `$host`, a dashboard on a public port other than 443 or 80 refuses every
  browser request. Setting `AGENTICLEDGER_API_KEY` closes the first, and
  `AGENTICLEDGER_PUBLIC_URL` with the port fixes the second.
- Now refused, and allowed before: a link on another site that points straight
  at a ledger page other than the dashboard (such as an export report), a
  keyless relay call from a desktop app page loaded from `file://` or an
  `http://` origin, and a browser at `http://0.0.0.0:8000` without the pairing
  key. See [who counts as the local machine](docs/deployment.md#who-counts-as-the-local-machine).
- A web page on another site is refused: it cannot read the dashboard, open
  the live socket, or write hook, telemetry or model-call records without a
  key. Programs that are not web pages (SDKs, hooks, curl, browser extensions
  and desktop webviews) can still write.
- The dashboard, live updates and paired devices work behind an HTTPS reverse
  proxy or tunnel. The proxy should pass `Host` through and send
  `X-Forwarded-For` and `X-Forwarded-Proto`. `AGENTICLEDGER_PUBLIC_URL` is
  also accepted as the dashboard's address, with or without sign-in. The
  [nginx example](docs/deployment.md#reverse-proxy) has the extra lines.
- Bedrock, direct capture: because the ledger signs with its own AWS
  credentials, a caller that is not local by the rule above needs an ingest
  key or team card. That includes agents calling a ledger in Docker, and an
  agent in a container calling a ledger on the host. The
  refusal is a 403 in the relay's `{"error": {...}}` shape.
- Bedrock, gateway mode: the ledger lends nothing, so this rule does not
  apply and callers in Docker or on the network need no key unless you set
  `AGENTICLEDGER_INGEST_KEY`. A call bound for the gateway is never signed,
  so the caller's own `Authorization` header reaches the gateway.

### Gateway

- A model call is now recorded at the other addresses gateways serve it at,
  not only the `/v1/` one: without the version prefix (`/chat/completions`,
  `/messages`, `/responses`, `/messages/count_tokens`), with a trailing
  slash, directly under a `v1/`, `openai/` or `anthropic/` segment with
  anything in front (OpenRouter's `api/v1/`, Cloudflare's gateway prefix),
  as `/engines/<model>/...`, and `chat/completions` under any prefix. Text
  completions (`/v1/completions`) are recorded too, and a streamed one is
  asked for its token counts like a chat call (Azure text deployments and
  paths from `AGENTICLEDGER_EXTRA_PATHS` are sent as written, as before). LiteLLM serves several of
  these, and a client set up with one of them was answered normally while
  nothing was recorded.
- Those calls also passed stop, budgets, rate limits and allow and deny lists
  untouched. They are now held to them like any other call, so a client on
  one of these addresses may see refusals it did not see before, and a
  streamed call there now carries the usage option. For
  `/engines/<model>/...` the model in the address is the one judged, as
  LiteLLM runs that one.
- **Stop all calls now refuses every POST the ledger would pass on**, not
  only the calls it records. Embeddings, images and calls in another
  provider's own format used to go through while stop was on. They now get
  429 `calls_stopped`, counted in `/metrics` but without a record. Only POST
  is stopped: GET, PUT, PATCH and DELETE, and `messages/count_tokens`, stay
  open.
- The address sent upstream is the address that was judged. Repeated slashes
  are dropped, an address with a `.` or `..` segment is refused with 400,
  and the address is encoded again on the way out, so an encoded `?`, `#`
  or `%` stays part of it. Addresses are matched as written: one with
  capital letters (`/v1/Chat/Completions`) is not a recorded call.
- On a model call address, a body that is not a readable JSON object is
  refused with 400 instead of being passed on: a form, a compressed (gzip)
  body, trailing bytes, nesting too deep, a number too long, or a `model`,
  `messages`, `input` or `prompt` of a type the ledger cannot read. It
  could not be recorded or checked, and some servers would still answer it.
  `messages/count_tokens` bodies are passed on as before.
- Still passed on without a record, and so outside budgets, rate limits and
  lists (stop does apply): embeddings, images, audio, batches,
  `responses/compact`, calls in another provider's own format (Gemini
  `generateContent`, Ollama's `/api/chat`, LiteLLM's `/vertex_ai/...` and
  `/interactions`), and anything else not listed above. A bare `/messages`,
  `/responses` or `/completions` counts only when its body names a model.
  List an exact path in `AGENTICLEDGER_EXTRA_PATHS` to record it as a
  chat-format call. A model with no price is recorded but adds nothing to a
  budget.
- Allow and deny lists, budgets and rate limits are for agents that call in
  the ordinary way. They judge the model named in the body (or in an
  `/engines/` address). A gateway that takes the model from somewhere else,
  such as LiteLLM's `?model=` in the address, runs that one. Do not rely on
  them against a client that sets out to disguise a call: restrict models at
  the gateway or provider for that.
- `python -m agenticledger.proxy --help` prints the settings list and exits.
  It used to start a ledger. Any other argument is refused, because this
  program takes none.
- [Preview and publish routing changes](docs/intelligent-gateway.md) from the
  dashboard. Adjust traffic shares and ordered fallbacks, then restore a
  previous version without restarting the proxy.
- Inspect provider formats, fleet policy and per-rule traffic. Issue and revoke
  team keys. Try a simulated busy model and fallback in the support desk demo.
- Published rules persist in the ledger database and override startup routes
  until an administrator restores startup settings. Use one active proxy.

### Dashboard
- Settings shows "not set" for a setting with no value.
- Follow the [support desk walkthrough](docs/dashboard.md#try-the-support-desk-demo)
  from Runs, inspect a trace and compare models on three verified cases.
- Open Savings directly and search for pages, settings and administrative tasks.
- Settings now has eight linkable sections, a configuration search and a
  compact section chooser on smaller screens. Existing Settings links open Overview.

### Production readiness
- [Review upgrade steps](docs/deployment.md#upgrade-checks-for-existing-installations).
  Compose publishes to loopback by default. Explicit configuration and secret
  files must be readable. Invalid privacy settings and budgets stop startup.
- Enforce project boundaries on fleet controls, require verified spend for
  blocking budgets and exclude URL queries from Uvicorn request logs.
- Share one application lifecycle across local listeners, drain stream writes
  and limit relay request and stream capture size to 32 MiB by default.
- Serialize billing account selection, count completed requests carrying
  warnings and recheck queued delivery permissions after audit writes.

### Commercial platform
- [Render tenant fleets and review deployment setup](docs/commercial-platform.md).
  Optional monthly request metering and signed exports survive trace retention.
- [Preview and enforce MCP resource and prompt grants](docs/agent-governance.md).
  Recipients can choose encrypted, leased handoff delivery. Fleet manifests
  include gateway-only ingress for labeled backends.

### Agent governance
- [Grant individual agents access to MCP tools and handoff destinations](docs/agent-governance.md).
  Fleet administrators can check permissions without dispatching, issue expiring
  credentials and revoke them in Settings. Execution defaults to off.
- Token management now requires a fleet administrator without a project scope.
  The existing ledger MCP endpoint retains its read permissions.

### Tenant isolation and high availability
- [Run an active proxy and standby per tenant](docs/tenant-clusters.md).
  PostgreSQL coordinates leadership and preserves rate windows and loop
  checkpoints. The Kubernetes renderer generates isolated namespaces,
  private services, probes, network policies and disruption budgets.
  Standalone operation remains the default.

### Enterprise governance
- [Coordinate budget reservations](docs/enterprise-governance.md) across workers
  and require one-time approval or deny live requests by policy. Both options
  default to off. Review requests and download audit counts in Settings.
- Approval transitions commit with their audit entries. Fleet-wide audit
  listing and verification now require an administrator without project scope.

### Intelligent gateway
- [Configure weighted model trials and fallbacks](docs/intelligent-gateway.md)
  by request size and tool needs. Inspect traffic and fallback attempts in
  Settings. Opt into a private, short-lived semantic cache for FAQ requests
  with local embeddings. All gateway features default to off.

### Replay evaluation
- [Cost optimization](docs/cost-optimization.md) ranks lower-cost trial
  candidates across current datasets. Inspect cost per successful task,
  open the exact replay and estimate savings for a share of monthly traffic.
- [Review answer meaning and confidence](docs/answer-reviews.md). Compare
  optional model judgments with human decisions, measure semantic similarity
  and inspect statistical uncertainty without changing release checks.
- [Check releases in the dashboard and CI](docs/regression-testing.md).
  Compare saved jobs or fresh outputs against reviewed cases, flag critical
  failures and return a nonzero exit code for blocked or unavailable checks.
- [Compare two to four models](docs/evaluation-datasets.md#compare-multiple-models)
  on the same cases with one cost review. Cancel individual models, compare
  saved reports offline and see the lowest cost per pass among eligible trials.
- Replay verified cases across traces in one dataset version. Review cost,
  cancel pending calls and reopen reports scored against the pinned checks
  and thresholds. [Try the simulated support desk](docs/replay-evaluation.md#replay-three-support-cases).
- Set versioned replay thresholds for step success, quality, tool accuracy,
  savings, cost per pass, P95 latency and sample size. Inspect missed targets,
  changed outcomes, forbidden phrases and exact tool arguments offline.
- Save versioned, project-scoped [evaluation datasets](docs/evaluation-datasets.md)
  from captured calls, review expectations and check saved replays. Imports
  start unverified. The support demo includes a simulated policy review.
- Compare tool order, arguments and response overlap on a saved replay.
  Set task checks for text, JSON and expected tools and see costs per
  passed step. Trial recommendations require complete, priced comparisons.
  See [the offline example](docs/replay-evaluation.md).

### Recovery, retention and project access
- Retention commits as a unit. Deletions wait for earlier queued captures
  and remove linked tool data and replay copies. Replays inherit the original
  user ID and capture policy. Completed reports reopen from retained records.
- Restricted viewers must have access to every call in an aggregate. Scoped
  live updates refresh authorized data without sending call details.
- Readiness checks detect an unavailable ledger. Recovery tests cover
  interrupted writes, migration, restores, provider outages and reconnects.

### Financial accuracy
- Call details now show the effective model, usage, rate source and price.
  Unknown costs remain distinct from free calls. Reports, exports, replay
  totals and notifications identify missing prices.
- Streaming and buffered usage preserve reasoning and one-hour cache
  counters. The pricing packs include corrected Sonnet 5, Gemini 2.5 and
  OpenAI rates. Budget reads retry when an in-flight hold clears during
  a database read.

### Performance and history
- Runs and traces now search and page through the whole ledger. The API
  supports stable cursors alongside offsets. The dashboard fetches a bounded
  page on live updates and searches metadata on the server.
- Indexed page selection, scoped call search and grouped report queries
  reduce data transfer and memory use. See [benchmark results](docs/performance.md)
  for timing, storage and throughput tradeoffs.

### Installation and releases
- The quickstart records a local trace without sending a paid request. It
  includes working OpenAI and Anthropic examples, Docker access instructions
  and upgrade guidance for both storage backends.
- Docker and Compose now route by request format when no upstream is set.
  Explicit gateway settings still take precedence. Compose keeps existing
  SQLite bind mounts and supports an opt-in named volume.
- The dashboard remembers verified pairing keys from Docker bridge clients.
- CI checks the installed wheel, dashboard and both architectures of the
  candidate image. Releases publish those tested artifacts. Only stable
  versions update the Docker `latest` and major.minor tags.

### Added
- Search the dashboard with **⌘K** or **Ctrl+K**. The palette follows
  history pages for runs and traces. Call searches support combined agent,
  model, project, run and trace filters before the result limit.
- Inspect a run on a collapsible timeline and play its anatomy on demand.
  The timeline distinguishes unknown costs from recorded zeroes and labels
  partial totals. Run cards and a spending chart compare loaded runs.
- Open a model call from the trace timeline directly in its expanded card.

### Changed
- Named runs launch once by default with either a positional name or
  `--run-id`. Add `--max-iterations 10` to keep the previous flag-based loop.
- Run budgets check prior spend before launching and stop when the ledger
  cannot verify spending. Whole-user erasure requires an unscoped admin.
- Updated Vite, nanoid, certifi and OpenTelemetry dependencies.

### Fixed
- Recover interrupted Claude settings changes and preserve concurrent edits.
  Dashboard restarts re-read TOML while keeping shell overrides.
- Reconcile spending after ceiling edits and repricing. Release reservations
  on configuration failures and other early exits.
- Stop active replay batches after the in-flight call. Save each new
  report under its own job ID, including failed, skipped and cancelled steps.
- Delete tool executions linked to an erased user's calls. Purge complete
  projects, including event-only traces and histories over 10,000 sessions.
- Correct compressed response lengths, Azure streaming prices and failed
  Responses API captures with missing usage. Count terminal stream failures
  even when the provider initially returned HTTP 200.
- Count cached input once in cross-provider cost estimates and withhold
  comparisons when original prices are missing.

## [0.16.0] - 2026-10-31

### Added
- **The step model: one timeline per trace.** A trace (one session) is
  now a tree of steps: model calls the proxy saw, tool runs the agent
  reported through hooks or the ledger derived from the wire, sub-agents,
  turns (one prompt and everything it set off), compactions, and plain
  OpenTelemetry spans. Every step has a start, an end, a status and a
  parent, and every link says how it was made: by an id in the data (a
  tool_use id, a parent span, a caller's parent_action_id) or by time.
  `GET /api/traces/{id}/steps` returns the tree; the dashboard's new
  **Timeline** tab draws it on one axis, folds sub-agents and turns, and
  opens each step to its input and output. OTLP ingest now keeps the
  whole span tree (tool and agent spans included) instead of only the
  model calls at its leaves, and a model call under a tool span hangs off
  it.
- **Runs, Traces, Reports.** The dashboard's navigation now says what it
  holds. Loop Lens remains the name of the runs view and its anatomy;
  Sessions is now Traces, and `#/sessions/...` links keep working.
- **The agent's own record, through Claude Code hooks.** `agenticledger
  connect claude-code --hooks` installs http hooks in the user's Claude
  Code settings; `POST /v1/hooks/claude-code` records what the agent did
  on its machine (tools run with input, output, duration and failures,
  permissions asked or denied with the rule, sub-agents, compaction,
  session start and end) as agent events joined to the session's model
  calls, shown on the trace's Timeline;
  `GET /api/sessions/{id}/events` returns the raw record. Hooks always get an
  empty 200, so the ledger can never block or rewrite the agent, and they
  work when a managed gateway keeps the proxy off the model path.
  Retention and session deletion now cover agent events and derived tool
  executions, not only the model calls. A session the proxy never saw a
  call for (Claude Code behind a managed gateway) still lists in Traces,
  with its event count, and opens on its Timeline.
- `agenticledger start --name <x>` now prints the matching stop command.
- **Every agent gets a name.** Headerless callers are now told apart by
  their instructions: the stable system prompt is fingerprinted into
  `unnamed-<fingerprint>`, so two agents with different jobs are two rows
  in the reports and two sessions in the record instead of one shared
  anonymous bucket. OpenRouter's `X-Title` names the agent and
  `HTTP-Referer` the app; OpenAI's `user` field fills the user.
  `POST /api/redetect` applies this to history.
- **Untagged batches show in Loop Lens.** An inferred run now appears
  once it has five or more calls, not only on a second iteration, so a
  script that never sent a run id still gets its job on the board. Single
  stray calls stay out.
- **OpenRouter Decisions recorded.** Calls to `/api/alpha/decisions`
  (TypeSafe's Jev and other decision models) are captured: questions as
  the system prompt, state as the message, answers with their confidence
  as the reply, and the cost OpenRouter charged as the cost. The SDK's
  `/api/...` path no longer doubles the `/api` an OpenRouter upstream
  already carries.
- **Reprice unpriced calls.** Calls recorded before their model had a
  price can be priced later: the Settings page button, `agenticledger
  pricing reprice [--name instance]`, or `POST /api/pricing/reprice`.
  Only unpriced calls are touched; the count goes to the audit trail.
- **Prices for GPT-6 Astra, Sol and Luna** (OpenAI) and **Jev** (TypeSafe,
  via OpenRouter) in the pricing packs.
- **Loop anatomy, replayed.** A run's overview and Compare now open with
  a stage that replays the recorded calls one at a time: the context pile
  fills to what the model read, a pulse goes into the model, the move
  goes out to the tool it called (or to its answer), and the result
  either rejoins the conversation or is dropped because the next call
  starts fresh. Two runs play side by side from the same start on one
  height scale, with play, pause, step and speed, running counters, and
  a strip of every call to jump from. A sentence under each run is
  derived from its calls (conversations, iterations, calls, how the
  context behaved). `GET /api/runs/{id}/calls` returns the slim rows
  behind it, no message bodies. `examples/loop-anatomy/` records a Ralph
  loop and a ReAct loop on the same task, tools and model, with a
  ten-minute talk track for presenting the two.
- **Sign in with your identity provider.** OpenID Connect, code flow with
  PKCE, ID tokens verified against the provider's keys (RS256 only, other
  algorithms refused by name), configured with `AGENTICLEDGER_OIDC_ISSUER`,
  `_CLIENT_ID`, an optional `_CLIENT_SECRET` and `_ROLE_MAP`. Groups map
  to the ledger's roles and the highest wins; a person whose groups map
  to nothing is refused with the groups named on screen and in the audit
  trail. A sign-in is a server-side row the browser holds an httponly
  cookie for: it ends after 12 idle hours or 7 days (both settings), on
  Sign out, or when an admin ends it (`POST /api/people/{id}/signout`);
  `GET /api/people` lists who has signed in. Mutating requests that ride
  a cookie must come from the dashboard's own origin (Sec-Fetch-Site or
  Origin), so a cross-site form cannot act as a signed-in person. Every
  audit row for a signed-in person names them by email. Keys keep working
  beside it for scripts and agents. `agenticledger idp` runs a test
  identity provider on loopback with four fake people so the flow can be
  tried without a real provider; every page of it says it is not for
  production. The dashboard's access panel gains Sign in and Sign out.
  `cryptography` is now a core dependency.
- **Access scoped to projects.** `AGENTICLEDGER_OIDC_SCOPE_MAP`
  (`group=project,...`) gives a signed-in person exactly the projects
  their groups grant, enforced in every read: the session and run
  lists, single sessions, calls and runs, search, reports and the CSV,
  exports, what-if, replay and its jobs, notifications, the project
  list, and every MCP tool. Anything outside the scope reads as not
  found, so existence is not revealed; work filed under no project is
  invisible to a scoped person until someone files it; a scoped editor
  can stop, end, rename and file only inside their projects. A person
  in no mapped group is unscoped and sees what their role allows, as
  before, and keys are always unscoped. The login audit row names the
  scope, `/api/people` and `/api/whoami` show it, and the access panel
  says it.

- **Bedrock through a company gateway.** `AGENTICLEDGER_BEDROCK_GATEWAY_URL`
  names a gateway that does Bedrock's authentication itself (the
  `CLAUDE_CODE_SKIP_BEDROCK_AUTH` setup many companies ship); Bedrock
  shaped calls are forwarded there exactly as the agent sent them,
  headers included, with no signing and no AWS credentials on the
  ledger's side. `/health` says "forwarding as sent to the gateway".
  Found on a company laptop where the agent answered while the ledger
  saw nothing.

- **Telemetry-only recording for managed laptops.** When an IT-managed
  settings file pins Claude Code's base URL and the proxy cannot sit in
  the request path, `AGENTICLEDGER_TELEMETRY_CALLS=1` records Claude
  Code's own `api_request` and `api_error` telemetry (sent to `/v1/logs`
  by user-level settings) as calls: model with Bedrock ids recognised,
  tokens, cache tokens, the cost Claude Code was charged, latency, the
  session, beside the tool executions the ledger already took from the
  same stream. Metadata only and no refusals, stated plainly in the
  guide; off by default so the proxy path never double counts.

- **Settings you can change from the dashboard.** Every row on the
  Settings page that the config file can set has a Change link: a
  choice list where the values are fixed, a password box for secrets,
  a text field otherwise. The value is written to the config file the
  running ledger loaded (`PUT /api/config`, audited; secrets written but
  never echoed), the page says it waits on a restart, and Restart now
  (`POST /api/restart`) re-executes the ledger in place and reloads the
  page when it is back. A row set by the environment says so, because
  the environment keeps winning. The config file gained sections for
  what only variables could set before: `[capture]`, `[loops]`,
  `[limits]` and `budgets.action`.

### Fixed
- **The run wrapper's "no calls reached the ledger" line no longer
  assumes the command failed.** When the agent answered but the ledger
  saw nothing, the usual cause is a base URL set in a managed or user
  settings file, or a company gateway; the line now says so and points
  at the check.
- **The dashboard's tab icon shows on Safari and phone home screens.**
  The only icon offered was an SVG, which Safari and iOS bookmarks do
  not use; a 256px PNG and an apple-touch-icon now ship beside it.
- **Security pass on the sign-in pages, webhook detection and logs**
  (code scanning). A failed sign-in page no longer prints the underlying
  error on the page; the person gets plain words and the detail goes to
  the server log and the audit trail. Provider-supplied text shown on
  those pages is HTML-escaped. A webhook's format is now decided by the
  URL's parsed hostname, never a substring, so a URL that merely contains
  hooks.slack.com elsewhere gets the plain payload. Request-supplied
  values are stripped of control characters before they reach the server
  log, so a request cannot forge log lines.

## [0.15.0] - 2026-09-27

### Changed
- **Credentials never ride in URLs.** The pairing link from
  `agenticledger share` and the dashboard's Pair a device now carry the
  key after the `#` (the URL fragment, which a browser never sends to
  any server), and the dashboard's live socket connects with a
  one-minute, single-use ticket from `POST /api/ws/ticket` instead of
  the key itself. Keys in query strings (`?api_key=`, `?token=`) are no
  longer accepted anywhere: they end up in access logs, proxy logs,
  browser history and Referer headers. A request that sends one gets a
  401 that says so, and a pre-0.15 pairing link opens the ⚿ panel with
  the same explanation. Headers are unchanged: `x-agenticledger-api-key`,
  `Authorization: Bearer`, `x-agenticledger-token`.

### Fixed
- **The wall holds under concurrency (#124).** Budget and run-ceiling
  checks read recorded spend, so parallel in-flight calls each saw the
  same remaining room and a burst could overshoot a cap by roughly
  concurrency times one call's cost. Each admitted call now reserves an
  estimate (its text at four chars per token plus its max_tokens, priced
  like any call) until its real cost is recorded, and gives it back on
  failure, drop, or refusal, so concurrent callers see each other. The
  one call that crosses the line still goes through, as a single caller
  always did, bounding overshoot to one call. Proven by a concurrent
  test against a slow upstream: eight simultaneous calls into room for
  three admit exactly three.

### Added
- **An audit trail a security team can accept.** Rows are hash-chained
  (prev_hash, row_hash, seq), keyed with HMAC-SHA256 when
  AGENTICLEDGER_AUDIT_HMAC_KEY is set and plain sha256 otherwise, with
  the difference stated plainly in SECURITY.md; GET /api/audit/verify
  walks the chain and names the first break. Coverage now includes what
  was silently missing: failed logins and forbidden attempts on every
  gate, rejected ingest credentials on the proxy path, MCP tool reads
  (naming the tool), and reports views. The recorded client address is
  the forwarded one, so visitors through nginx or a tunnel no longer all
  read as 127.0.0.1. GET /api/audit filters by action, actor, target,
  since and until and pages with before_seq, and the Settings page shows
  the trail with filters, paging and a verify button. Writes fail open by default
  and are counted (agenticledger_audit_dropped_total) and logged;
  AGENTICLEDGER_AUDIT_STRICT=1 refuses any audited action the log
  cannot record, and mutations now record before they act so that
  refusal is real. Rows leave the box as JSON lines on stdout
  (AGENTICLEDGER_AUDIT_STDOUT) and as OTLP log records whenever OTel
  export is configured, the external anchor for the chain.
- **The unpriced-model budget policy is explicit.** A model with no
  price cannot be counted. It passes uncounted by default, stated on the
  settings page and in the docs, and `AGENTICLEDGER_BUDGET_UNPRICED=refuse`
  turns it away while any budget applies.
- **Fleet refusal controls.** Stop all calls (`POST /api/stop`, lifted
  with `DELETE`) is the emergency stop for every agent at once: each call,
  replays included, is refused at the wall with who stopped it and how to
  lift it, and the stop survives a restart until someone lifts it. The
  dashboard engages it from Loop Lens with a confirm and shows a banner
  on every page while it is on. Model and provider allow and deny lists
  (`AGENTICLEDGER_ALLOW_MODELS`, `DENY_MODELS`, `ALLOW_PROVIDERS`,
  `DENY_PROVIDERS`, globs, case-insensitive; deny wins) refuse with the
  rule named, and a team card can carry its own four lists that narrow
  the fleet's but never widen them. Every refusal is now on the record:
  rate-limit and loop-guard refusals, which used to vanish, land as
  amber `blocked:` rows like budget, ceiling and kill-switch refusals,
  and `/metrics` counts them by reason
  (`agenticledger_refusals_total`, `agenticledger_calls_stopped`). A
  loop block is lifted without a restart from the session in the
  dashboard (`DELETE /api/sessions/{id}/loop-block`), re-arming the
  guards from that point. Refuse only, reason named: nothing is
  rewritten or rerouted.
- **Complete history (#122).** Lists used to stop at the newest 50, so
  older work fell off the dashboard as history grew. `GET /api/runs` and
  `GET /api/sessions` now page (`limit` up to 500, `offset`) and filter
  on the server (`project`, `status`, `model`, `since`, `until`, `q`,
  `run_id`), answering with `X-Total-Count` and `X-Next-Offset` headers
  while keeping the array shape existing clients read. The sidebars show
  the real total, load older rows with one press, and apply the project
  filter server-side so a filtered view reaches everything. A single
  call has a link of its own: `#/sessions/<id>/calls/<action_id>` opens
  the session with that call expanded and in view, and expanding a call
  puts that link in the address bar. The dashboard wordmark now reads
  as the website sets it, AgenticLedger.
- **Reliable native notifications (#123).** Every webhook the ledger
  sends now leaves through one door: tried three times with backoff off
  the request path, said once per window (a crossed daily budget once a
  day instead of on every call after it, a flagged loop once per ten
  minutes), and recorded in a delivery history the Settings page shows
  with a Send a test notification button (`GET /api/notifications`,
  `POST /api/notifications/test`). Slack incoming webhooks, Discord
  webhooks and PagerDuty Events v2 are recognised from the URL and get
  their native shape (`AGENTICLEDGER_ALERT_FORMAT` overrides,
  `AGENTICLEDGER_ALERT_PAGERDUTY_KEY` for the integration key); the plain
  JSON payload is unchanged for everything else. New events: `run_ended`
  and `run_failed` summaries when a run goes quiet (a watcher every
  minute; nothing announced twice, even across restarts), `run_blocked`
  once per run and reason per hour when a call is refused at the wall,
  and `test`. With `AGENTICLEDGER_PUBLIC_URL` set, every notification
  about a run or session links straight to it. The `[alerts]` section of
  the config file now holds all of this. `/metrics` counts deliveries
  by outcome.
- **The compliance document set.** `docs/compliance/` holds what a
  security or privacy review asks for, written to be attached as is: a
  data-flow diagram with every hop in and out of the proxy, a
  data-processing description with an Article 30 record and a DPA annex
  for operators who run the ledger for others, a subprocessor statement
  (none: the software runs where you install it and sends the project
  nothing), the HIPAA posture (no BAA needed; how to deploy inside a
  covered entity), a SOC 2 and ISO 27001 control mapping with a test,
  workflow or setting as evidence for every row, and the support window.
  The window is now stated: the latest minor receives every fix, the
  previous minor receives security fixes for 90 days after the next
  minor ships. SECURITY.md, the README and the deployment guide link to
  the set.
- **Icons and colors for runs and sessions.** A loop or a session can
  carry an icon and a color, chosen in the dashboard's label editor from
  a picker like Notion's (30 icons, 8 colors), so a wall of loops reads
  at a glance. They ride the label row next to the name, pin and
  project, and `PUT /api/labels/{scope}/{ref_id}` takes `icon` and
  `color` with the same partial-update rules (absent is untouched, `""`
  clears). Rows from `/api/runs`, `/api/runs/{id}` and `/api/sessions`
  carry both, and the audit trail records them with the rest of the
  label change. The two lists live in one place on the server
  (`agenticledger/proxy/marks.py`) and the dashboard's copy is held to
  it by a test.

## [0.14.0] - 2026-09-16

### Changed
- **The dashboard gets a visual facelift** matching agentic-ledger.dev: the
  approved geometric raccoon, the charcoal and ice-blue palette, shared
  navigation, metric strips, cost charts, and a recorded-event timeline in
  Loop Lens. Sessions gain an Overview while keeping Calls, Flow, Trace, all
  inspector tabs, and replay. Dark and light appearance and phone navigation
  remain supported. It is a presentation change only: no API, capture,
  pricing, or enforcement behavior moved, and the honest-state labels, the
  detail-fetch loop guards, and the accessibility landmarks are preserved.
  Covered by an expanded dashboard smoke suite (16 end-to-end tests,
  including a request-storm regression, ceiling save/block/allow against a
  real ledger, unknown-price handling, light-theme persistence, and mobile
  layouts at 320, 390, and 768px).

### Fixed
- **Run detail reflects a confirmed ceiling, label, or status change even
  when no new call arrives.** It merges the refreshed run summary into the
  open detail without reintroducing the detail-fetch loop.

## [0.13.1] - 2026-09-16

### Fixed
- **`doctor` no longer reports a healthy install as broken.** Its health
  probe still imported `httpx` after the httpx2 move (#93), so on every
  correct 0.13 install it failed with "No module named 'httpx'" and
  doctor called the working install BROKEN, advising the user to
  uninstall it while endorsing a stale pre-migration copy. The probe now
  imports httpx2, and a regression test runs it against a real
  interpreter so a future dependency rename fails the suite instead of a
  user's machine.

## [0.13.0] - 2026-09-15

### Added
- **The landing overview** (refined after review). The unselected
  Loop Lens pane, once a bare "select a run", is now a working overview
  scoped to the CURRENT project filter (the numbers move with the list,
  not stuck on all runs), led by a "Run overview" heading and a
  "Latest N loaded runs · <scope>" line by the figures. It has three
  parts: an attention queue of flagged and blocked runs, each with what
  happened, which run, when, and Inspect ("Needs attention" is live
  concerns only; deliberately blocked runs get their own informational
  section with their real dates, never dressed up as urgent); an
  active-now table; and a recent-runs table (run, observed state,
  recorded spend, calls, last activity). Every figure is scoped to the
  loaded runs and points to Reports for period and project breakdowns;
  selecting a row opens the detail. It stays visible at every width,
  including phones (the overview is the mobile home, itself navigable).
  Three honest states: this overview, a first-call onboarding when
  nothing has been captured, and an explicit "could not load runs" with
  Retry on a fetch failure, so a broken connection never shows the
  reassuring fresh-install message.
- **The premium dashboard (docs/design/premium-dashboard.md).** The
  full redesign ships in this release. Foundations: spec color tokens
  with dark, light, and system appearance (browser-local, resolved
  before first paint), flat surfaces with shadows reserved for
  overlays, the permanent footer replaced by an About menu. Run
  detail: one open metric strip (Recorded spend, Run ceiling with an
  honest accounting track and a validated editor, Model calls),
  Overview / Activity / Cache subtabs, the recorded-concern band with
  Inspect, What-if and Replay as secondary tools, and status labels
  that state only what was observed (Completion declared, Calls
  blocked). Sessions: flat rows, call columns (time, model, one
  status by precedence, latency, cost with Unknown stated), and a
  four-tab call inspector (Response, Tools, Prompt, Raw). Reports:
  money-first model table with share-of-spend and expandable
  technical detail, a continuous date axis with zero-filled days,
  calendar-week aggregation past 31 buckets, and chart values as
  text. Navigation: hash routes for tabs, runs, and sessions; deep
  links, reload, and Back/Forward preserve the investigation; links
  never carry credentials.
- **Direct-LAN https (#118).** AGENTICLEDGER_TLS=1 adds a
  dashboard-only https listener (default port 8443) beside the plain
  http agent port, with a self-generated certificate reused across
  restarts. share --wifi prints the https pairing link and says
  squarely that the phone will warn once. The agent port stays plain
  http on purpose: SDK clients verify certificates; humans can tap
  through a warning.
- **The compressor chain, verified (#114).** docs/chaining.md: put a
  context compressor (Headroom) behind the ledger with one upstream
  URL; the ledger records and refuses first, the compressor shrinks
  second, and your own numbers measure the compressor's savings. The
  chain mechanics are proven by tests/test_chaining.py: intact reply
  through two real proxy pipelines, both hops recorded, run
  attribution kept.
- **The migration page (#112).** docs/migrating.md translates Helicone
  and LangSmith concepts, gives the two-line switch for each, and says
  honestly what you gain (local-first, refusal, loops, the audit) and
  what you lose (evals, hosted team dashboards, gateway extras).
- **Session cards show their run (#91).** A session that belongs to a
  run wears a small chip with the run's name; clicking it jumps to
  that run in the Loop Lens.
- **The audit tells partial coverage from full (review catch).** One
  cached call among fifty no longer earns "nothing missed": coverage
  is compared against the repeats, and a partially_cached verdict
  carries the remaining eligibility and the fix.
- **The cache audit (#113), the 0.13 headline.** A run's detail gains
  one line under the spend meter: the repeat-discount the run was
  eligible for and did not receive. RECEIVED dollars are exact (the
  provider reported the cache traffic; the packs know the rates).
  ELIGIBLE is a stated-method estimate (text length / 4 chars per
  token) that the exact figure replaces once caching is on. Every
  verdict carries its reason and its one-line fix: caching never
  requested (with the provider-specific request change), unstable
  opening (with the exact first divergent character), too short
  ("you're fine"), well cached ("nothing missed"), or not auditable
  (capture level strips prompts). GET /api/runs/{id}/cache-audit for
  API clients. The audit reads the record and does arithmetic; it
  never touches traffic.
- **The blessed install path (#117).** The README leads with
  `uv tool install agentic-ledger` (pipx equally): one isolated shim on
  PATH, so shadow installs become rare and doctor-detectable. `agenticledger
  upgrade` now recognizes pipx-, uv-, and Homebrew-managed installs
  and runs the managing tool's own upgrade command instead of handing
  the user homework (dev `--from <repo>` included), and doctor's
  multi-install verdict recommends migrating to the immune setup.
- **Gemini CLI auto-detection (#67).** Proxy requests carrying Gemini CLI's
  documented `GeminiCLI` User-Agent prefix are now attributed as `gemini-cli`,
  including integrated variants; BMAD riders still take precedence.
- **Per-framework redetect results (#70).** The Settings maintenance action
  now reports how many newly attributed calls belong to each detected
  framework, and `POST /api/redetect` exposes the same breakdown for API
  clients.
- **First-load, loading, and not-found states.** The overview shows a
  loading line until the first runs fetch settles (so a slow tunnel
  never flashes the false "first install" onboarding), and a deep link
  to a deleted or unknown run shows a real "Run not found" with a
  return to the overview instead of silently falling through.
- **Accessibility groundwork.** Landmark structure (header/nav/main),
  a skip-to-content link, accessible names on the icon-only chrome
  buttons, a real expander button in Reports, and Space-key
  activation on the overview rows. (The deeper keyboard and
  target-size pass is tracked for 0.14.)

### Fixed
- **A runaway fetch loop that could exhaust the browser
  (ERR_INSUFFICIENT_RESOURCES).** Selecting a run while any run was
  active drove the detail view into a tight loop, firing thousands of
  `/api/runs/{id}` requests a second until the browser ran out of
  connections and the detail never rendered. Cause: the run selection
  synced two ways (URL to state and state to URL) through a guard that
  ping-ponged when the selected id was seeded empty, flipping selection
  every commit. The sync now never echoes a selection that already
  matches the URL, and the detail refetches only when the selected
  run's own call count changes. Verified: zero refetches on a static
  run while another loops, bounded live updates on the active run, and
  correct URL routing across selections.
- **The topbar no longer overflows at 320px.** It wraps now; verified
  no horizontal page scroll at a 320px viewport.
- **A pairing key no longer lingers in the address bar.** The QR link's
  `?api_key=` was read into storage but left in the URL, so a copied
  link leaked full access. It is scrubbed to storage on load now;
  only the deliberate pairing flow carries a key.
- **The kill switch reports failure.** Block and Allow-calls-again had
  no error path: a failed block closed the dialog as if it worked
  while calls kept flowing. They now show a working state, block
  duplicate submits, and surface a visible error telling the operator
  the block did not take.
- **Selecting run after run keeps the URL honest.** An earlier guard
  used a boolean that a no-op could wedge, so every other selection
  silently failed to update the URL (copied links and Back then
  targeted the wrong run). It tracks the routed id now; verified three
  sequential selections produce three correct hashes.
- **A run's data can't render under another run.** The detail and
  session-calls fetches are guarded against out-of-order completion,
  so a fast switch never misattributes one run's record to another
  the operator might then act on.
- **Fetch failures never masquerade as emptiness.** A failed
  `/api/sessions` no longer shows "nothing captured yet", a failed
  search no longer reads as "no matches", and the runs error clears on
  a successful retry instead of sticking over loaded data. Each is a
  distinct error state with Retry.
- **`Completion declared` is not painted green.** The badge used the
  favorable-financial color, reintroducing the success inference the
  label was worded to avoid; it is neutral accent now, per the spec.
- **A typed ceiling can't leak between runs, and a failed save keeps
  your input.** The editor resets on run switch and closes only on a
  confirmed save; a rejection preserves the value and words itself as
  "may not have saved, reopen to confirm" rather than a false
  certainty.
- **"Recorded concerns", not "Needs attention".** The landing matches
  the detail band and the spec: a flagged run is a recorded concern
  with its date, not a standing imperative to-do.
- **The brand mark is home.** Clicking the logo or wordmark now
  returns to the Loop Lens overview and clears the open run, the way
  a product's name is expected to behave. (A deselect also correctly
  clears the stale detail, which it silently kept before.)
- **Returning to a tab keeps your place.** Going to Settings and back
  to a run (or between tabs) dropped the selection to the empty list;
  a mount-order race echoed an initial null selection into the URL,
  erasing the run. Tabs now restore their last selection.
- **The light-mode header is readable.** The topbar kept a hardcoded
  dark background while its text went dark in light mode; it uses the
  panel token now, so nav is legible in every theme.
- **Narrow-width polish.** One pane at a time below 960px (was 720),
  and at 320px the page no longer expands past the viewport and the
  call-row and control layouts tighten instead of wrapping awkwardly.
- **Sidebar rows breathe.** A run or session name gets its own line
  (wrapping to two, in sans-serif); status and right-aligned cost sit
  beneath it instead of competing on one crushed row.
- **The iteration chart shows its scale**, like the reports chart:
  "tallest bar = $X/iteration".
- **The session card's run chip no longer crushes to an empty pill.**
  A long session name shared one ellipsized row with the run chip and
  won: the chip clipped to a blank blue lozenge (user screenshot). The
  title now truncates first (full id on hover) and the chip keeps its
  run name with its own ellipsis.
- **An operator-stopped run is amber, not red.** The stopped badge
  wore failure's color, against the product's own rule that red means
  broke and amber means refused on purpose.
- **A failed ceiling save is unmissable.** Saving a run's cost ceiling
  showed nothing on failure, leaving the user trusting a wall that did
  not exist. The editor now shows saving, then the confirmed value or
  a red inline error stating the wall is unchanged.
- **doctor --fix checks the shadow's resurrection vector even when
  healthy.** The python.org PATH prepend survived four evictions
  because fix mode returned early on a clean verdict and never offered
  the zprofile cleanup. A healthy machine can still carry the vector;
  now --fix always looks.
- **Pre-forward refusals leave a record (#115).** A credential-less
  Bedrock call or an unconfigured Azure upstream was refused with no
  trace: three refused calls once produced an entirely empty
  dashboard. Refusals now ride the standard capture rail (normalized
  request, 502 with the reason, zero cost, attribution intact), so a
  run of pure refusals still shows its tile with the reason one click
  away.

### Changed
- **The HTTP client layer moved from httpx to httpx2 (#93).** Same
  public API, the ecosystem's successor package (Starlette's test
  client already uses it, and the OpenAI SDK ships it as an experimental
  opt-in extra). This retires the old
  `<1.0` version cap, which was one popular-framework bump away from
  colliding with users' environments at install time. Verified three
  ways: the full suite, the wire-truth parity goldens byte for byte,
  and a live proxied run end to end.

## [0.12.0] - 2026-08-30

### Added
- **`agenticledger share`: the dashboard in your pocket, over https
  (#110, part 2).** One verb for "get my dashboard onto another
  device": the default opens an https tunnel you own (via cloudflared,
  no account needed) and draws a QR code in the terminal — point the
  phone's camera and the dashboard is in your hand. `--wifi` prints
  the same-network link without a tunnel, `--rotate` mints a fresh key
  (every paired device un-pairs at once), `--stop` closes the door and
  the old link dies. No relay of ours: traffic flows only through your
  machine and the tunnel provider you chose.
- **`doctor --fix` (#116).** Doctor stops handing you homework: --fix
  evicts shadow installs (keeping the highest-versioned working copy,
  each shadow removed with its own interpreter's pip), offers to
  comment out the python.org PATH prepend in ~/.zprofile (asking
  first — it is your shell config), and re-diagnoses. Also: the
  version-skew verdict now refuses to advise a downgrade when the
  running service is newer than the shell's shadowed install.
- **The run wrapper says when nothing reached the ledger.** A loop
  whose command failed before calling any model used to end with "open
  the dashboard" — an empty dashboard. It now says plainly that zero
  calls arrived, that the command's own output has the reason, and
  what to try.
- **`run --name`: aim a wrapped loop at a named ledger.** The one verb
  that didn't speak --name now does — `agenticledger run my-test
  --name scratch -- <cmd>` resolves the instance's recorded port and
  points the child's base URLs there.
- **`start` verifies the voice on the port is its own child.** When
  the port was already taken, the new proxy died while start polled
  /health, got an answer from the squatter, and declared success with
  a dead pid. It now refuses with the fix named.
- **A refused signal is not a dead process.** `_alive` treated
  permission-denied (EPERM) as "not running", making status and doctor
  lie inside sandboxes and containers. You cannot be refused
  permission by a process that does not exist.
- **A named instance can never borrow the real database.** Found in
  user zero's hands: a config file with `[proxy] db` pointed the
  scratch instance at the everyday ledger's database — two writers,
  one SQLite file. The config file describes the everyday ledger;
  named instances now always keep their own database (an explicit
  AGENTICLEDGER_DSN on the start command remains the deliberate
  override).
- **The dashboard wears its instance name.** A named ledger's
  dashboard shows an amber name chip in the topbar and puts the name
  in the tab title, so a scratch or demo dashboard can never pass for
  the real one.
- **Named instances (#108).** `agenticledger start --name demo --port
  8003` runs a second ledger BESIDE the everyday one instead of
  displacing it: own state directory, own log, own database, own share
  tunnel. `stop`, `status`, `logs`, and `share` all take `--name`;
  plain `status` mentions the named instances it can see, and doctor
  reports every ledger on the machine. Born from our own demo rig,
  where recording meant the real ledger had to step aside.
- **Direct Bedrock capture speaks Converse (#111).** Modern boto3
  agents use the Converse and ConverseStream APIs; those calls passed
  through the ledger unpriced. A second Bedrock adapter now converts
  Converse shapes to the pipeline's common dialect at the boundary, so
  loop stitching, tool pairing, drift diffs, and cache-aware pricing
  all work unchanged — including the direct-JSON event stream, tool
  streaming, and the same SigV4 re-signing wall as InvokeModel.
- **The dashboard fits a phone (#54).** Under 720px it shows one pane
  at a time — the list, or after a tap the detail with a back button.
  Tabs stop wrapping, wide tables scroll inside themselves instead of
  being clipped, the footer wraps like prose, and the page never
  scrolls sideways. Desktop is untouched.
- **Flip between runs and sessions on the phone.** Both detail views
  gain prev/next arrows and a "2 / 5" position marker (phone widths
  only — desktop already shows the list) walking the list in its
  rendered order: pins, sort direction, and project groupings
  included.
- **Pair a device from the dashboard.** The ⚿ panel gains a "Pair a
  device" button: the server draws the pairing link as a QR code
  (tunnel link when `share` is running, wifi link otherwise) — behind
  the admin gate, since the code carries the key.
- **The remote guard (#110, part 1).** The default bind is 0.0.0.0, and
  until now an unconfigured install was an open book to anyone on the
  network. Now loopback callers keep the zero-config open dashboard,
  while callers from any other machine must present an auto-generated
  remote key (created once, stable across restarts, stored like an SSH
  key). `agenticledger remote` prints the pairing link for your phone
  or another machine. Setting AGENTICLEDGER_API_KEY still switches to
  full explicit-key mode, unchanged.
- **`uvx agentic-ledger` just works** — the package now also installs a
  command named after itself, so the uvx one-liner needs no --from.

### Fixed
- **Phone polish from user zero's screenshot.** A named run no longer
  prints its name twice (the id line earns its row only when it differs
  from the shown name), "1 iterations" became "1 iteration" everywhere
  counts are written, the version chip yields its topbar space on
  phones (it lives on in Settings), and nothing clips off the right
  edge anymore.
- **One name for the credential: the pairing key.** The feature spoke
  three dialects (`share` the verb, "pairing link" the artifact,
  "remote key" the credential); now you share the dashboard via a
  pairing link that carries the pairing key. The key file renames to
  `pairing.key`, and an existing `remote.key` is adopted in place so
  no device is silently un-paired. "Remote" survives only where it is
  genuinely about location (the guard's refusal).
- **`aws login` heals a running ledger.** The Bedrock signer resolved
  once at boot, so credentials appearing later (a login, a fixed
  profile, an installed dependency) silently demanded a restart nobody
  would guess at. A Bedrock call finding no signer now retries the
  chain live (throttled), and the fix takes effect within seconds.
- **The credential story is visible everywhere it matters.** /health
  and `agenticledger status` report the Bedrock signing state with its
  reason; `agenticledger doctor` gains a "Bedrock credentials" section
  that tells this shell's chain apart from the running service's — the
  distinction that cost the original hour.
- **Bedrock's credential refusal names the actual reason.** When the
  AWS chain fails (an expired `aws login` session, a missing crt
  dependency, a broken profile), the 502 now carries the chain's own
  message instead of a generic "set credentials and restart" — that
  generic line cost a three-layer debugging dig on a real machine.
- **A rejected dashboard backs off instead of besieging.** A dashboard
  holding a stale key (after `share --rotate`) retried its websocket
  several times a second, forever. Reconnects now back off from 3s
  doubling to 60s while the server refuses, and reset the moment a
  connection succeeds.
- **Tunneled and reverse-proxied visitors are judged by who they are,
  not where they enter.** cloudflared, tailscale serve, and nginx all
  deliver visitors from loopback; the guard now honors the forwarded
  client address, so `share` visitors face the key exactly like direct
  remote ones. Spoofing the header can only make a caller look more
  remote, so it fails safe.
- **/api/whoami obeys the remote guard** — a keyless remote caller was
  told "everything open" while every data endpoint refused it.
- **The ⚿ key panel says which side of the line you are on**: on the
  ledger's own machine it now explains that no key is needed there and
  when one would matter; on a paired device it identifies the remote
  key. Saving or clearing a key on an open local server no longer looks
  like it "didn't take" — the panel states that keys are ignored here.
- **status and doctor probe the port the service actually runs on.** The
  service inherits its env (including the port) at start, but status and
  doctor run later in shells without that env and probed the default
  port, misreading a healthy service on :8003 as down. The port is now
  recorded at start and read back while the process lives.

## [0.11.0] - 2026-08-23

### Added
- **`agenticledger doctor`.** One command, the whole truth of a machine:
  every install on PATH in shell-resolution order and who shadows whom,
  the Python that owns each with a real import probe (wrong-architecture
  wheels and missing dependencies surface here, and a Rosetta-world
  install is reported as a fact, not a failure), the background service
  and whether it serves older code than what is installed — each finding
  with the exact command that fixes it. Written from a day of exactly
  these problems.
- **The spend meter: the bill, before the bill.** A run's detail now
  reads its money live — spent so far, burning $X/h (the last hour's
  pace), and "at this pace $Y by 8:00 AM" — and any run can carry a
  **cost ceiling**: once spend reaches it, the proxy refuses further
  calls (amber, `run_ceiling_reached`, costing nothing) until you raise
  or clear it. Set it from the run detail while the loop runs; it rides
  the label row, so it survives restarts, and it walls inferred runs the
  same as named ones. A webhook alert fires at 80% of the ceiling. The
  $6,000-overnight story, answered at the wire.

### Fixed
- **The open-server notice stopped celebrating.** The ⚿ panel described a
  server with no access key in green, as if an unlocked door were good
  news. It now states the fact in amber and says what to do before
  exposing the server (set AGENTICLEDGER_API_KEY and restart).
- **The status summarizer stays out of loop inference (#102).** Every
  Claude Code invocation fires a third call — a status summary on the
  MAIN model — that the haiku-only utility rule classified as real work,
  inflating step counts and perturbing streaks. It is now recognized by
  shape (small cap plus the state template's two markers), regardless of
  model or framework label, so BMAD-style methods are covered too. Three
  corpus goldens flip utility_call to true; that diff is the proof.

## [0.10.0] - 2026-08-23

### Added
- **Live Loop (#96): watch a run while it runs.** Every run's detail now
  has "Calls, as they happen": every call lands there the moment the
  proxy captures it — time, iteration, model, tokens, latency, cost, and
  its verdict (blocked amber, error red, flags named), clicking a row
  opens its session. The websocket event grew the substance to make that
  possible instead of forcing a page-level refetch; stats and the
  iteration bars keep ticking as before. Built against the UI honesty
  rules: absolute times (nothing freezes), colors only as judgments, raw
  ids visible, the run's status lives in ONE place (the badge) — an
  earlier draft repeated it in the panel header with different words,
  which read as two disagreeing states, and was removed — and "ok" means
  200: probes and transient failures the ledger counts apart show their
  status code, muted, instead.

- **Project-scoped reports (#107).** A project dropdown on Reports (same
  vocabulary as the Sessions and Loop Lens filters, run-default groups
  included) scopes every number on the page — spend per day, model mix,
  latencies, agents, teams, cache savings — and the CSV export, to one
  project. Resolution follows the same three-source rule the sidebar
  files sessions by: hand label, then app binding, then run inheritance.
- **`agenticledger upgrade` (#92).** Self-upgrade with the Python that owns
  the install — no more guessing which pip. Prints old and new version and
  the restart reminder; `--from <path>` upgrades from a local checkout;
  pipx/uv-tool/Homebrew installs get the right one-liner instead of a
  behind-the-back pip fight. Network touched only when you run it.
- **The sessions sidebar reads as projects (#105).** The all-projects view
  now shows a heading per project with its sessions beneath. Sections sit
  in pure recency order, unfiled included — whichever group spoke most
  recently is on top, so brand-new work is never buried. A session nobody
  filed still belongs to its run, so the run acts as its default group
  (and shows in the dropdown under "runs"); only truly runless,
  projectless sessions land under "unfiled". Clicking a heading focuses
  that group. The Loop Lens dropdown lists unfiled runs the same way, so
  an auto-run can be focused there too.
- **`agenticledger run <name> -- <command>` names the loop (#104).** One
  word in front of the command you already run: the command runs once per
  launch, each launch counts as the next iteration of the same run tile,
  and the child environment now also carries `ANTHROPIC_BEDROCK_BASE_URL`
  so Bedrock clients are attributed the same way. `--project acme` files
  the run under a dashboard project as it starts, and the rename editor on
  a card now opens prefilled with a human-chosen id instead of blank. The
  loop flags (`--max-iterations`, `--budget`) still work with a name in
  front; without a name the runner keeps its old loop defaults.
- **The raccoon is the logo now.** One drawing everywhere: the header
  mark, the favicon, the README, and the Loop Lens mascot all share the
  bookkeeper's face (`docs/raccoon.svg` for anything outside the app).
- **The napping raccoon snores.** Three tiny z's drift up from the
  sleeping bookkeeper's head on ended runs, one after another. Still
  for anyone who prefers reduced motion.

- **AWS Bedrock, signed (0.10 Phase B, part 2).** The ledger holds its
  own AWS credentials, read from the standard chain only (environment,
  profile, instance role; nothing in its config file), strips whatever
  signature the client attached, and re-signs the rebuilt request as the
  very last step before sending, for plain and streaming calls alike.
  Without credentials it refuses Bedrock calls with the fix named.
  `pip install "agentic-ledger[bedrock]"` adds the signing library.
- **AWS Bedrock, direct (0.10 Phase B, part 1).** The ledger speaks
  Bedrock's InvokeModel wire: `model/<id>/invoke` and its streaming
  twin are captured, the model comes from the path, Anthropic-shaped
  bodies normalize as such, and the binary event stream is decoded for
  the record while the bytes pass through to the client untouched.
  Records wear the `bedrock` label and price as the Claude model the
  id names. Signing lands in part 2. Guide: docs/integrations/bedrock.md
  (the LiteLLM gateway path works with any version).
- **Azure OpenAI (0.10 Phase A, step 4).** The first provider added
  through the new adapter contract. Deployment paths are captured, the
  request's deployment name is kept as the model id while the price
  comes from the model the response names (so `prod-chat` running
  gpt-4o is billed as gpt-4o), and records wear their own `azure-openai`
  label so Reports separate Azure from OpenAI. With no upstream
  configured the ledger refuses Azure calls with the fix named instead
  of forwarding them to api.openai.com. Guide: docs/integrations/azure-openai.md.

### Changed
- **Phase A's exit gate: the published numbers hold.** After the
  canonicalization layer, the provider package, the attribution
  pipeline, and Azure, `scripts/loadtest.py` was re-run interleaved
  against v0.9.3 on the same machine: 2,580 to 2,800 calls/s for both,
  p50 within a millisecond, no systematic difference. The adapter layer
  costs nothing measurable on the hot path.
- **One attribution pipeline (0.10 Phase A, step 3).** "Which run is
  this call?" is answered by one resolver with two verbs: the kill gate
  reads, capture reads then commits, and a refusal at the wall commits
  too. Inside, the loop engine's read path and write path now share one
  signature key and one liveness rule instead of four copies. The
  corpus proves resolve and commit agree across real loops.
- **Provider adapters (0.10 Phase A, step 2).** The OpenAI chat,
  Anthropic, and Responses-API wire formats each live in their own
  adapter under `proxy/providers/`, and one registry answers every
  dispatch question (which path, which response body, which stream)
  in the exact order the old scattered checks used. Every adapter must
  state, in writing, how run and session tags survive its wire. The
  wire-truth corpus replayed byte-identical through the move.
- **One canonicalization layer (0.10 Phase A, step 1).** Every rule
  that turns wire content into stable meaning now lives in
  `proxy/canonical.py`, in one documented table where each entry names
  the real traffic that demanded it and the fixture that pins it. The
  loop engine consumes the stable view and never hashes wire bytes
  itself; a test enforces that invariant.

### Fixed
- **Purging a project reaches run-inherited sessions.** Delete-with-purge
  only knew two of the three filing sources (hand labels, app bindings),
  so a project whose sessions were filed via their run's `--project`
  survived its own purge: the project row vanished, the loop and its
  sessions stayed. The purge collector now resolves membership by the
  same three-source rule the views use.
- **MCP and the API tell the same run status.** The MCP tools carried a
  mirror copy of the status derivation, which had drifted: over MCP a
  revived run still read "ended" forever and a long-dead flagged run
  still read live. Both surfaces now share one derivation, pinned by a
  test that asks both about the same revived run.
- **A dead upstream leaves a record (#106).** A call whose upstream
  connection failed (refused, DNS, TLS, timeout) used to return a bare
  500 and vanish from the ledger entirely. The flight recorder now
  records the attempt: a 502 capture naming the failure, the same story
  to the agent, on both the plain and streaming paths.
- **A run that speaks again is live again.** The runner's "loop exited"
  marker used to hold forever: rerun the same run name and it read
  "ended" even while calls were streaming in — the live state was
  unreachable for wrapped runs after their first launch. The marker now
  holds only until a call newer than it arrives; the runner ending the
  loop anew holds again.
- **Run cards state N models instead of spelling out all N.** Ten Bedrock
  ids were eating the tile; the card and the detail header now show the
  first model plus "+9 more", the full list on hover.
- **The amber tower stands where the loop was stopped.** A refused
  fresh-context knock used to file with no iteration number and sort into
  a "?" bucket before iteration 1. It now numbers itself as the iteration
  it was attempting (blocked after 3 real ones reads as iteration 4), and
  retries in the same refused session keep that number.
- **Inferred runs survive restarts (#100).** The signature table that
  recognizes "this is the same loop knocking again" lived in RAM, so
  every proxy restart orphaned auto-detected runs: the next iteration
  opened a fresh tile, and a stopped run's wall no longer matched its
  loop — it bit the Bedrock E2E three times in one day. Signatures now
  write through to the store on every change (off the request path,
  flushed at shutdown) and reload at boot, so the next iteration joins
  the same tile and the wall holds. Named runs never had this problem;
  now neither do organic ones.
- **Bedrock calls wear a Bedrock mark.** The provider chip did not know
  AWS model-id shapes (`us.anthropic.claude-...`), so Bedrock runs showed
  a puzzling generic "U". They now get their own orange **B**, AWS
  Bedrock, so a glance says where the bill goes.
- **Anonymous agents no longer share a fallback session (#103).** Calls
  with no session header and no detectable fingerprint used to fall
  into one daily bucket, `auto-<date>`, and since runs ride sessions, a
  stranger's calls could inherit another agent's run: observed live
  when Claude Code's Bedrock utility calls were filed under
  openclaw-main, on its bill. The bucket is per-agent now
  (`auto-openclaw-<date>`, `auto-unattributed-<date>`).
- **A conversation's first call no longer splits from its thread (#90).**
  The last of Claude Code's per-request salt: an injected system message
  arrives as a block array on the opener and as a plain string on the
  follow-up. Same words, different shape, different hash. Found by
  replaying the wire-truth corpus; fixed in the new canonicalization
  layer, where text-only block arrays now hash as the string they mean.

## [0.9.3] - 2026-08-22

A patch for a bug the new wire-truth corpus caught on its first day.

### Added
- **A wire-truth corpus and parity harness.** Real captured exchanges
  (Claude Code's main, companion, tool-round, and status-summary calls,
  quirks intact, secrets scrubbed) now live in `tests/fixtures/wire/`,
  and every test run replays them through the full capture pipeline
  against recorded goldens. Any change to what the pipeline produces
  must explain itself in a golden diff. `scripts/wiretap.py` records
  new fixtures from any client.

### Fixed
- **Non-streaming responses no longer turn to garbage when the client
  speaks brotli or zstd (#101).** Modern clients advertise encodings
  the proxy cannot decode; the upstream obliged, and the proxy forwarded
  undecoded bytes with the encoding header stripped. Streaming calls
  never hit it, which is why it hid. The proxy now asks upstreams only
  for encodings it can decode, whatever the client asked for.

## [0.9.2] - 2026-08-19

The retest release. Every entry below exists because the project's
first user sat down, tried the primary scenario of each feature with
their own hands, and filed what actually happened. Nineteen findings
across two rounds; the kill switch, the loop engine, and the runner
all keep their word now, and a raccoon keeps the books.

### Added
- **Sidebar lists flip between newest and oldest first (#87).** A small
  toggle above the run and session lists reverses the time order;
  pinned items keep floating to the top either way.
- **The bookkeeper raccoon.** Every run in the Loop Lens has a small
  hand-drawn cartoon raccoon whose expression is the run's status:
  bright-eyed with the faintest bob and comic speed lines while the
  loop spends, a curious head-tilt and a little amber flag in hand on
  flagged runs, happy eyes when the loop declares victory, asleep and
  slow-breathing when it goes quiet, and knocked out cold
  (X eyes, holds perfectly still) while its calls are blocked. Inline
  SVG, no assets fetched, no layout shift, and it stands still for
  anyone who prefers reduced motion.

### Changed
- **Bare runner invocations get readable names (#84).**
  `agenticledger run` without `--run-id` used to mint `run-3f2a9c1d`;
  now it names the run after the folder and the minute
  (`bmad-test-0819-1936`). An explicit `--run-id` still wins.
- **Compare runs names its columns and colors only judgments (#88).**
  The delta column's "B − A" now points at columns labeled "A · run"
  and "B · run", and colors mean opinion, not arithmetic: money, time,
  and flags go green or red; shape metrics (iterations, calls, tokens)
  stay neutral, because a 1-iteration ReAct run is not "better" than a
  3-iteration Ralph run, it is just built differently.
- **The kill-switch buttons say what they do (#81).** "Stop" and
  "resume" both promised process control the ledger does not have. A
  running run now offers "block calls", an ended run offers "block
  future calls", and a blocked run offers "allow calls again", with
  tooltips that spell out the truth: blocking refuses calls at the
  proxy so they cost nothing, it does not kill your process; allowing
  restarts nothing. The refusal message and status tooltip use the same
  words.

### Fixed
- **Re-running a run id continues its iteration count (#85).** Each
  runner execution used to number its iterations from 1, so reruns of
  the same `--run-id` piled new calls onto old iteration numbers ("2
  iterations" hiding five executions). The runner now asks the ledger
  where the run left off and continues: 3, 4, 5. Offline or brand-new
  runs start at 1, exactly as before.
- **An iteration row says how many sessions it holds (#86).** A row
  aggregating several sessions (a reused run id, merged identical
  loops) used to show a single session id as if it were the whole
  story; the user drilled in, found 2 of the row's 10 calls, and
  rightly called it wrong. Such rows now read "5 sessions".
- **A silent dashboard no longer freezes in time (#82).** With no traffic
  there were no websocket events, so "ago" timestamps and
  inactivity-derived statuses kept whatever the last render said: an
  always-on agent's run read "running · 1m ago" over an hour after its
  last heartbeat. The page now re-fetches once a minute even when
  nothing is happening, so what you read is what is true.
- **Thread stitching survives Claude Code's per-request salt (#89).**
  Found by the user's stuck-loop test raising no flag: Claude Code
  re-salts the SAME conversation on every request (a billing-header
  nonce that changes per call, cache markers that migrate between
  blocks), so every call hashed as a brand-new thread, silently
  disabling step counts, tool pairing, the repeat detector, step
  budgets, and the block-mode circuit breaker. Message hashing now
  ignores the salt, so a stuck agent flags at the third identical
  tool call the way it always claimed to.
- **The wall now holds against retries and companion calls (#77).**
  Observed live in the retest: blocking a loop's main call let the
  client's automatic retry through 1.5 seconds later, billed. Refusals
  now register with the loop engine, so every follow-up a walled
  session fires (retries, Claude Code's context companion) hits the
  same wall, files under the same run, and costs nothing.
- **Stopping a loop no longer launders its identity (#78).** The
  iteration after a resume used to appear as a brand-new auto-run
  while the resumed run played dead. A walled run's signature now
  stays alive while its loop keeps knocking, so the next iteration
  after resume continues the same run.
- **Loop grouping survives Claude Code's salted prompts (#80).**
  Claude Code stamps every invocation's system prompt with unique
  noise (a billing-header nonce, session-UUID paths) and races two
  differently-shaped calls per invocation, which fragmented one
  5-iteration loop across three inferred runs. The loop signature now
  hashes only the prompt's stable content, and every signature a
  session exhibits points at its run, so the whole loop lands on one
  tile no matter which call wins the race. Simultaneous distinct
  loops keep separate identities: a live signature is never stolen.
- **Blocked calls are amber in the iterations table too (#79).** The
  wall's refusals in a run's per-iteration breakdown now show as
  "blocked", not as red errors, matching everywhere else; their row
  is marked with a wall sign instead of a phantom iteration number.
- **The raccoon no longer vanishes behind long run ids.** The status
  badge and mascot are laid out beside the name instead of inside its
  truncation, so only the name ellipsizes.
- **The kill switch now stops inferred runs (#74).** Stopping an
  `auto-run-*` run detected by the loop engine used to change the badge
  and nothing else: the next iterations sailed through, because they
  arrive as brand-new sessions carrying no run id. The enforcement gate
  now resolves incoming calls to their inferred run the same way the
  loop engine groups them (session state, then the fresh-context
  signature), so a stopped loop's next iteration hits the wall no
  matter how it identifies itself. Other agents are untouched, and
  resume restores flow.
- **`agenticledger run` attribution survives `.claude/settings.json`
  (#73).** Claude Code applies a project's shared settings env over the
  process environment, which silently erased the runner's tagged base
  URL: the terminal said one run, the dashboard recorded another. The
  runner now maintains `.claude/settings.local.json` (which outranks
  the shared file) with the tagged URL for the duration of the run,
  preserving any real local settings byte for byte and cleaning up
  after itself, including leftovers from a crash.
- **Stop and resume update both panes together (#75).** The sidebar
  tile and the detail header now flip in the same render; the tile no
  longer keeps its old badge until something else refreshes it.
- **A renamed run can no longer read as two runs (#76).** The detail
  header shows the custom name with the raw id right under it (click to
  copy), the sidebar tile shows the id as a second line, and the
  single-run API now carries the name just like the list does.
- **The kill-switch control matches the run's state (#72).** A running
  run and an already-ended run no longer share one ambiguous button:
  blocking an ended run id is a pre-emptive wall for calls that may
  arrive under it later (an always-on agent, a restarted loop), and the
  control now says so. No more "stopping a stopped run". The final
  button wording is #81's, above.

## [0.9.1] - 2026-08-04

### Added
- **`agenticledger pricing update`.** Fresh prices without upgrading:
  one explicit command fetches the current packs from the repository
  into `~/.agenticledger/pricing/`, strictly validated before anything
  is installed, overriding the built-ins on the next proxy start. The
  only network call the CLI makes, and only when you run it; the ledger
  still never fetches anything on its own.
- **The price-drift bot.** A weekly workflow compares the pricing packs
  against the community price database (LiteLLM's MIT-licensed file)
  and opens a review PR when a comparable model's price moved: applied
  to the packs, never merged by a machine, and intentionally red in CI
  until the golden assertions are updated alongside. Zero-price
  community entries are treated as placeholders, not reprices. Packs
  also gained a "checked" date: when a human last verified them against
  the provider's page. Runs in the repo only; installed ledgers fetch
  nothing.

## [0.9.0] - 2026-08-04

The trust release. Every claim in it is enforced by CI: the full suite
runs against real Postgres, performance numbers are measured by a
script anyone can rerun, cost math is pinned by golden tests, and
databases from old releases must open forever. Also the release where
the first outside contributor arrived: welcome, @matheusfrta.

### Added
- **CSV export for the by-model report.** `GET /api/reports.csv?days=N`
  and a download link on the Reports tab, credentials kept in headers.
  Contributed by @matheusfrta, the project's first outside contributor.
- **ARCHITECTURE.md.** One page for contributors: the shape of a call
  through the proxy (diagrams included), a module map with a "change it
  when" column, the design rules the code holds itself to, and an honest
  limitations section. Linked from the README and CONTRIBUTING.
- **Re-run detection over history.** When the detector learns a new
  framework (OpenClaw last week, whoever is next), calls captured before
  that knowledge sit as "(unattributed)". A settings-page action (and
  `POST /api/redetect`) re-runs detection over history and names them in
  place: gaps only, attribution set at capture time is never touched,
  idempotent, audit-logged. Data fixes ship as product, not as somebody's
  hand-run SQL.
- **The kill switch.** A running loop gets a stop button. Stopping a run
  refuses its further calls at the wall before they cost anything, with
  the budget wall's own semantics: captured with a "blocked:" reason,
  amber in the dashboard, never counted as an agent error, and the
  configured refusal status (429, or 402 for clients that retry). The
  wall survives proxy restarts, resume lifts it with one click, both
  actions are audit-logged, and the run wears a "stopped" badge
  everywhere, MCP included. The agent being stopped cannot lift the
  wall, because it lives outside the agent's reach.
- **Upgrade-safety tests.** Databases created by past releases must open,
  migrate, and keep their history under current code, forever: CI now
  proves it against frozen schema snapshots from real release tags (a
  0.6.0 SQLite file, a 0.8.2 Postgres schema with UUID-typed ids and
  float4 costs). Writing them found one more truth: rows stored under the
  old float4 column keep their precision noise after the type migration,
  so costs are now also rounded to 8 decimals on the way out of the
  store, matching the write-side contract and erasing the legacy noise.
- **Pricing is data now.** Model prices moved out of Python into plain
  JSON packs (`agenticledger/pricing_data/`, one file per provider) that
  anyone can PR without touching code: see docs/pricing.md. The runtime
  loader is forgiving, the test suite is strict (schema-checked packs
  plus golden cost assertions pinning the math to known rates), so a
  typo fails CI with the file named, and a wrong price cannot ship
  silently. Runtime overrides behave exactly as before.
- **The accuracy method is documented.** docs/accuracy.md explains what
  guards the cost math in CI and gives a five-minute parity check
  against the Anthropic or OpenAI console, including the legitimate
  differences to rule out first. The claim stays "if we disagree with
  your bill, that's a bug"; now the reader can test it.
- **Published performance numbers.** The README now carries a measured
  table (sustained calls per second, added latency, database size and
  dashboard latency at one million calls) and the reproducible
  `scripts/loadtest.py` behind it. Measuring found a missing timestamp
  index: the 30-day report at a million calls dropped from 2.4 seconds
  to 0.7 after adding it (both backends, migrated in place).

### Fixed
- **The Postgres backend now returns exactly what the SQLite backend
  returns.** Running the full test suite against real Postgres for the
  first time surfaced 29 latent bugs with one root cause: backend-native
  types leaking through the store boundary. Costs were stored as float4
  (silently shaving precision the accuracy promise depends on),
  action ids were typed UUID so a non-UUID id was silently dropped by the
  fail-open save path, aggregate rows leaked Decimal into JSON encoding,
  and JSONB fields came back as strings where SQLite returned parsed
  objects. One plain-types contract now shapes every Postgres row, ids
  are TEXT, numerics are double precision, and existing databases migrate
  in place on startup. CI runs the entire suite against Postgres on every
  push so the two backends can never drift again.
- **`config set` now creates its file in one fixed place.** With no config
  file anywhere, `agenticledger config set` created `./agenticledger.toml`
  in whatever directory it was run from. That reopened the trap the 0.8.2
  database fix closed: a later `config set` or service start from another
  folder resolved a different file, so the setting quietly went missing
  (observed live). When no config file exists, the new file now lands at
  `~/.agenticledger/config.toml`, the path every directory falls back to.
  An existing `./agenticledger.toml` is an explicit choice and keeps being
  edited in place, and the command still prints the full path of the file
  it touched.

## [0.8.2] - 2026-08-02

### Added
- **OpenClaw traffic names itself.** OpenClaw cannot send identifying
  headers, so its calls landed as "(unattributed)" in the by-agent tables.
  The detector now recognizes its self-identifying system prompt (verified
  against live captures) and tags the framework and agent as openclaw.
  Merely talking about OpenClaw does not count, and a BMAD persona hosted
  inside OpenClaw still files as BMAD, same as on any other host.

### Fixed
- **The background service now keeps its database in one place.** The
  default database path was relative, and `agenticledger start` inherits
  the directory it was run from. Start the service from one directory,
  restart it from another, and the proxy quietly created a second empty
  database there: the dashboard opened blank and the day's captures looked
  lost (they were still in the first directory's file). When nothing names
  a database, the service now uses the absolute path
  `~/.agenticledger/agenticledger.db`, so the data lands in the same place
  no matter where `start` was run. An explicit `AGENTICLEDGER_DSN`, a `db`
  value in agenticledger.toml, and foreground `agenticledger serve` behave
  exactly as before. Migration note: if you relied on the old behavior and
  have an `agenticledger.db` next to your project, point the service at it
  with `agenticledger config set proxy.db sqlite:///path/to/agenticledger.db`
  (or set `AGENTICLEDGER_DSN`); `start` prints a note when it spots such a
  file that it is no longer using.
- **Config commands name the exact file they touched.** `config set` and
  friends printed a bare "agenticledger.toml", so two shells in different
  folders could quietly edit two different files while believing they
  shared one (observed live: a budget wall stayed up because the unset
  edited the wrong file). All config command output now prints the
  absolute path, and the settings page shows the absolute path of the
  file the proxy actually loaded.

## [0.8.1] - 2026-08-02

### Fixed
- **Zero config now includes the upstream.** With no upstream configured,
  the proxy routes each call by the wire format it speaks: Anthropic-style
  calls (`/v1/messages`) go to api.anthropic.com, OpenAI-style calls to
  api.openai.com. Until now the default sent everything to OpenAI, so an
  Anthropic agent's first call on a fresh install bounced. An explicitly
  configured upstream behaves exactly as before: one proxy, one provider,
  your word wins, mismatch hints included. The settings page says
  "auto: by call format" so the behavior is never a secret. Found by
  walking a brand-new user's path: fresh venv, pip install, connect
  OpenClaw, ask the first question.

## [0.8.0] - 2026-08-01

Built and hardened through two real-framework test rounds (BMAD v6 and a
Dockerized OpenClaw), which produced twenty-plus findings, every one
fixed and re-verified in the same session it was found.

### Added
- **Replay the whole run** (flagship). 0.7 answered "what would this *call*
  look like on another model?"; 0.8 answers the question that actually
  decides a model switch: would the whole loop have survived? Pick a run or
  session, pick a destination (a free local model counts), and every step
  re-executes with its original inputs. `POST /api/replay/batch` starts a
  background job; `GET /api/replay/jobs/{id}` reports progress and the
  result. Honest by design: each step is the real captured moment, not a
  pretend re-run, since a different model would have steered a different
  conversation after step one.
- **The report card.** Forty side-by-sides don't get read, so each replayed
  step is graded (did it answer, did it reach for the same tools) and the
  batch collapses to one line: "34 / 40 moments matched", with the fumbles
  listed and everything else one click away. Cost is totalled both ways
  ("$0.00 on qwen vs $0.0963 original").
- **Names, pins, projects.** Sessions and runs get human names ("the
  overnight auth fix" instead of `cc-73a26366`), a ★ pin that keeps them at
  the top, and a project they can be filed under, with a project filter over
  both lists. `PUT /api/labels/{scope}/{id}`, `GET /api/projects`.
- **Projects can exist first, and fill themselves.** "+ project" (or
  `POST /api/projects`) declares a project before anything is filed under
  it, optionally bound to an app id: sessions and runs carrying that app
  tag file themselves under the project, including everything already
  captured, since the match is computed when you look, not stamped at
  capture. A hand-assigned project always beats the rule; auto-filed chips
  say `·auto` and explain themselves on hover. `agenticledger connect`
  already writes the app tag, so a connected framework can land in its
  project from the first call.
- **Settings page** (`GET /api/settings` + ⚙ in the dashboard): what the
  proxy is actually running with (config file in effect, upstream, budgets,
  capture and retention, replay targets), each row labeled with where its
  value came from (file, env, or default), what it means in plain words,
  and exactly where to set it. Read-only, admin-only, secrets never shown.
- **`agenticledger connect <framework>`**: wire claude-code, BMAD, or
  OpenClaw to the ledger without memorizing anyone's config schema. The
  OpenClaw writer detects Docker installs (and uses host.docker.internal,
  since localhost inside a container is the container), satisfies its
  validator's models-array demands from the config's own model list, and
  attributes runs via the URL path because OpenClaw can't send headers.
  Everything written is printed; existing files are backed up and merged.
- **`agenticledger config set/get/unset/path`**: change one setting from
  the terminal; the writer reuses the template's own commented lines, so
  the file stays readable and no key is ever typed blind.
- **The dashboard diagnoses its own silence.** A ledger with zero captures
  shows a wiring checklist in the proxy's own concrete URLs (base URL,
  the /v1 form, Docker's host.docker.internal, upstream match) instead of
  a blank page, because wrong wiring produces silence, and silence must
  say what to check.
- **Report cards are durable and find the reader.** A finished batch
  comparison reopens itself when its session is selected, survives proxy
  restarts (rebuilt from the ledger's own replay records), labels its
  columns "original, really ran" vs "replay: answer only, nothing
  executed", numbers its rows with the same #N as the session's call
  list, and explains its headline fraction in plain words.
- **Sessions grew a header** (human name, always-visible copyable id, team
  and project chips, live totals), **calls grew numbers and honest token
  figures** (full input including cache reads/writes, split on hover; no
  more "2 → 352 tok" next to a $0.34 price), the call list reads
  newest-first, and Reports gained a **By-project** table.
- **Provider marks**: every model carries a small colour chip: clay
  Anthropic, teal OpenAI, purple for anything running locally (detected
  from the model name, so an LM Studio qwen is never mislabeled as
  OpenAI). Deliberately not the providers' logos: no trademarks shipped,
  no CDN fetches, nothing leaves your machine.
- **The header shows the running version** (with a DEV tag for editable
  installs and an explanation of why their stamp can lag), and the filter
  dropdown gained an **★ all starred** view.
- **A quiet console footer**: one line at the end of the page with the
  local-first promise and links to agentic-ledger.dev, the repo, and the
  issue tracker. No sticky bar, no viewport tax.

### Fixed
- **UI copy dropped its em-dashes.** Every tooltip, hint, and panel now uses
  plain punctuation. The "no value" placeholder in tables stays.
- **Deleting a session no longer summons the browser's stock popup.** The
  × now opens an inline confirmation on the card itself (call count, a
  red "delete permanently", and a Cancel), matching the project-delete
  flow instead of `window.confirm`.
- **Danger buttons are actually red.** A stylesheet-order tie was quietly
  painting the project-purge (and now session-delete) confirm buttons the
  same blue as every other button.
- **Upstream detection matches hostnames, not substrings.** The
  wire-format-mismatch hint decided "this is Anthropic/OpenAI" via
  substring search on the whole URL, so a gateway named
  `not-anthropic.com.example.dev` could trigger a bogus hint (also flagged
  by CodeQL). It now parses the URL and compares the hostname exactly.
- **Log lines can't be forged via the model id.** The "no pricing for
  model" warning logged the request-supplied id raw; newlines are now
  stripped so a crafted id can't inject fake log entries (CodeQL).
- **The MCP get_session and search tools stop firehosing.** Found live when a real
  MCP client met a 1.6MB session: full conversation snapshots were being
  dumped into the asking model's context. Sessions now return compact
  per-call summaries by default: everything about each call, a content
  preview, and the byte sizes of what was withheld, with the action_id to
  drill in via the explain tool. `include_messages=true` remains the
  explicit firehose. Search had the same disease (three hits once weighed
  498KB) and got the same cure.
- **Red means "your agent had a problem", nothing else.** The errors
  column no longer counts Claude Code's routine quota probes or upstream
  429/503/529s that clients retry through; both are labeled on the call
  (probe, transient) and excluded from every error count, completing what
  the blocked-vs-errors split started.
- **BMAD v6 was entirely undetected**: its personas ship as host-tool
  skills, not system prompts, so a full real project ran through the proxy
  tagged plain claude-code. The detector now reads skill invocations (last
  one wins) and the installed-skill listing; merely *talking about* BMAD
  still doesn't count.
- **Failed calls always say why and where** ("upstream 404 on POST
  /v1/messages (no error body)"). A red badge with no reason was a dead
  end, and a wire-format mismatch (Anthropic agent, OpenAI upstream) now
  names itself instead of masquerading as "model does not exist".
- **Flow no longer draws one story as islands**: a detected persona change
  between consecutive calls becomes an inferred (dotted) handoff edge.
- **The report card resets when you switch sessions**: session A's
  comparison no longer haunts session B's page.

## [0.7.0] - 2026-07-31

Teams, free time travel, and the start of premiumness. Every feature and
fix below was hand-tested in a full guided walkthrough (16 findings filed
during testing, all fixed and re-verified) plus a second retest round.

### Added (premium ops)
- **One config file instead of nine env vars.** `agenticledger init` writes
  a commented `agenticledger.toml` (upstream, keys or key-file paths,
  budgets, replay targets); the proxy loads it at startup. Environment
  variables always win over the file, so Docker/Kubernetes deployments are
  unaffected.
- **Background service commands.** `agenticledger start` detaches the proxy
  (survives the terminal closing; logs to ~/.agenticledger/proxy.log),
  `status` reports version/port/store health, `stop` shuts down cleanly,
  `logs -f` tails, `serve` keeps today's foreground mode for containers.
- **The ledger look** — a CSS-only design pass: layered surfaces with real
  elevation, tabular numerals everywhere a figure appears, calm 160ms
  transitions, refined tables, gradient spend bars, styled scrollbars.
  Color stays reserved for meaning (green money, amber walls, red breakage,
  purple replay lineage).

### Fixed & improved (0.7 walkthrough findings)
- **Blocked is not broken.** Calls the ledger refuses on purpose (budget
  walls) are now counted as *blocked* (amber) everywhere, never as errors
  (red) — reports, session cards, call badges. A healthy wall no longer
  makes a healthy agent look sick.
- **Dead cards answer 403, not 401.** A revoked or invalid team card gets a
  final "no" instead of a retry-inviting "authenticate again" — no more
  agent retry bursts after revocation. Missing keys still get 401.
- **Sessions say whose they are and how they're doing**: team badge, red
  tile + "N failed", amber "N blocked" on every session card.
- **By-team report answers "who ran dry?"**: errors and blocked columns
  plus each team's spend-today against its card's daily allowance.
- **Replay panel redesigned**: destination first (labeled by where it goes —
  "local — localhost:1234", not a wire-format name), then a model box that
  lists what the destination actually serves (local servers are asked via
  /v1/models), remembered across panels. Unrecognized model names route to
  your only configured target automatically.
- **Replays wear their lineage**: purple session tiles, a replay badge, and
  "↩ Open original" jumping back to the call that was re-run.
- **Errors name the address they couldn't reach** ("is LM Studio running?"),
  and a call whose reply was all tool calls says so instead of showing an
  empty response box.
- **Keys can come from files**: every AGENTICLEDGER_*_KEY accepts a _FILE
  variant (Docker-secrets pattern) so secrets stay out of shell history.
- **Run badges explain themselves**: hover "complete" vs "ended" for the
  plain-words difference (declared victory vs just stopped).

### Removed
- **The classic dashboard.** /classic and the embedded single-file
  dashboard are gone; the web app has been the real dashboard since 0.3.
  A source checkout without a Node build now gets build instructions at /.

### Added
- **Cross-provider replay.** ↻ Replay now crosses providers: a captured
  Claude call can re-execute on an OpenAI-format model and vice versa —
  tool_use/tool_result blocks become tool_calls/tool messages, schemas
  swap between input_schema and function.parameters, and the system prompt
  moves to the right place, automatically. Configure per-provider targets
  (`AGENTICLEDGER_REPLAY_OPENAI_KEY`/`_URL`, `..._ANTHROPIC_...`); point
  the OpenAI target at LM Studio and replaying captured Claude calls on a
  local model is free. Captures containing images are refused with a clear
  reason instead of being mangled; the replayed call is stored under the
  provider that actually served it.
- **Cost what-if** (`GET /api/whatif` + widgets in run and session views):
  reprice any run, session, or call's captured token counts on another
  model — "this run on haiku: $0.31 instead of $4.20" — pure arithmetic,
  zero API calls, no key needed. Cache tokens repriced under the target
  family's convention; clearly labeled an estimate.
- **Team cards** (virtual keys): mint ingest-role tokens via
  `POST /api/tokens` — each opens the proxy, attributes every call to its
  team, and can carry its own daily budget enforced in-path with
  `Retry-After`. Reports gains a by-team spend table. The shared
  `AGENTICLEDGER_INGEST_KEY` keeps working unchanged; cards are stored
  hashed and shown once.
- **⚿ in the topbar** — a small panel (not a browser popup) that sets or
  clears the stored dashboard access key, no more `?key=` URL trick. Before
  saving, the server identifies the key (`GET /api/whoami`): master key,
  named viewer/editor/admin token, or — plainly warned — a team card, which
  opens the relay for agents but not the dashboard. Minted tokens pasted
  into the ⚿ field now authenticate too (the header the dashboard sends
  previously only carried the master key).

## [0.6.1] - 2026-07-30

Nineteen fixes across two rounds of a full hands-on user walkthrough —
every finding was filed as an issue during the test, fixed, and re-verified
live before this release. Round two added: an instant run-end signal
(`POST /api/runs/{id}/end`, fired by `agenticledger run` on exit, so runs
read `ended` the moment the loop stops), size-based prompt-drift call
selection (no more diffing Claude Code's hidden title-generator prompt),
latency percentiles computed over successful calls only, a `partial` badge
for aborted streams, and comparison-layout polish.

### Fixed
- **Budget blocks no longer cause client retry storms** (#27): budget 429s
  carry an honest `Retry-After` (seconds until the UTC-midnight reset;
  session budgets never reset so they send none), rate-limit and
  loop-breaker 429s carry a short one, and `AGENTICLEDGER_BUDGET_STATUS=402`
  opts into Payment Required, which clients never retry.
- **Replay preserves block-form system prompts** (#25): Claude Code sends
  `system` as content blocks; these are now flattened into the stored
  system_prompt and passed through verbatim on replay instead of being
  silently dropped.
- **Finished runs read `ended`, not `running` forever** (#17): a run with
  no promise and no flags flips to `ended` once its last call is older than
  the run-gap window.
- **Prompt drift compares the real prompt, not Claude Code's utility
  probe** (#19): the diff now selects the first substantive call (first
  with a system prompt, then first non-trivial).
- **Replay errors show the reason** (#24, #26): upstream status and detail
  render in the panel, and a 401 explains that a subscription login is not
  an API key, pointing at the console and the free LM Studio path.
- **Comparison durations format sanely** (#20): seconds under two minutes,
  and deltas invisible at display precision show "=" instead of "−0.0 (-31%)".

### Added
- **Cache-write visibility** (#16): call cards show a ✍ written chip next
  to the ⚡ cached one, and the replay side-by-side includes cache figures —
  the "why does a 6-token call cost $0.23" mystery now answers itself.
- **Models everywhere they were missing** (#18): run cards, the run detail
  header, and the comparison's configuration table (now always visible)
  name the models involved.
- **Local-time reports** (#22): `/api/reports` accepts `tz_offset_minutes`
  and the web app buckets days in your browser's timezone; budgets and the
  digest remain UTC.
- **Readable spend-bar labels** (#21): "Jul 29" instead of a bare "29".
- **Cache explained in-UI** (#23): hover titles on the cache tile and
  columns plus a footnote defining cache Δ.
- **Relative timestamps on session and run tiles** (#14): "2h ago" makes
  the newest-first order visible.

## [0.6.0] - 2026-07-28

### Added
- **Replay.** Re-execute any captured call from the dashboard (or
  `POST /api/replay`): same messages, system prompt, tools, and sampling
  parameters, on the original model or a swapped same-provider one — then
  compare output, tokens, cost, and latency side by side. Replays are
  stored as first-class ledger calls linked to the original
  (`framework=replay`, `parent_action_id`), so what-if experiments are
  themselves audited and priced. The proxy never stores agent credentials,
  so replay uses its own key: set `AGENTICLEDGER_REPLAY_API_KEY` to enable
  (unset = feature off).
- **Prompt drift in run comparison.** Comparing two runs now also diffs
  their system prompts and opening instructions — the recorder-native
  answer to "what did I actually change between these runs."
- **Latency percentiles and error rates in Reports.** p50/p95/p99 latency
  and error counts per model and per agent (`percentile_cont` on Postgres,
  nearest-rank on SQLite).
- **Per-user daily budgets.** `AGENTICLEDGER_BUDGET_USER` caps spend per
  `user_id` per UTC day — the budget follows the user across sessions,
  blocking with 429 before the call reaches the provider.

## [0.5.1] - 2026-07-28

### Security
- **Cleared all CodeQL path-injection alerts in SPA asset serving.** The
  asset route validated containment with a prefix `startswith` check (the
  sibling-directory bypass shape). Assets are now served by exact-name
  lookup against the directory listing — the request name is only ever a
  dictionary key, so user input never becomes a filesystem path. Behavior
  is strictly tighter: only files literally present in the build output
  can be served. Code scanning now reports zero open alerts.

## [0.5.0] - 2026-07-28

### Added
- **Reports view — where your money goes.** New tab in the web app (and
  `GET /api/reports?days=N`): spend per day, model mix, per-agent totals,
  and **signed cache savings** — what your prompt-cache traffic would have
  cost at full input rates minus what it actually cost, per provider
  convention. Heavy cache writes that never get read back show up as a net
  cost rather than being clamped to zero.
- **Daily digest webhook.** Set `AGENTICLEDGER_DIGEST_HOUR` (UTC hour) and
  the proxy POSTs a last-24h summary — spend, calls, cache savings, top
  models and agents — to `AGENTICLEDGER_ALERT_WEBHOOK_URL`, formatted to
  render nicely in a Slack incoming webhook.
- **Run comparison in Loop Lens.** Pick any two runs with the new ⇆ toggle
  and get a side-by-side diff — cost, iterations, calls, tokens, flagged
  calls, duration, each with a signed delta and percentage — plus both
  cost-per-iteration ribbons on one shared scale. Built for the
  change-the-prompt-and-rerun workflow: did the new run actually get
  cheaper, shorter, and cleaner?

### Fixed
- **The header's live dot now tells the truth.** It was static CSS — green
  forever, even with the proxy shut down (dogfood report). It now tracks
  the WebSocket connection state: green while connected, red with a
  "disconnected — proxy unreachable, retrying" tooltip while down, and it
  recovers automatically when the proxy comes back.

### Added
- **OTLP `http/protobuf` ingest.** `/v1/traces` and `/v1/logs` now accept
  the protobuf encoding alongside JSON (needs `opentelemetry-proto`,
  shipped by the `[otel]` extra; the Docker image includes it). Protobuf
  batches produce the same deterministic action_ids as their JSON twins
  (trace/span ids are normalized from proto3-JSON base64 back to OTLP/JSON
  hex), and success responses are returned in the caller's encoding. Python
  OTel SDKs now work with a bare
  `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:8000` — no Collector
  bridge, no `http/json` override.
- **Session delete in the web app.** Session cards grew a hover-reveal ×
  that deletes the session's captured calls (confirmation required; audit-
  logged; editor role when auth is enabled) — matching what the API always
  allowed via `DELETE /api/sessions/{id}`.

### Changed — BREAKING
- **Full naming cleanup: every technical name is now `agenticledger`.**
  The pre-rebrand `agentledger` slug is gone from the entire surface — one
  hard cut while the install base is small, so the brand and the commands
  finally say the same thing. What stays the same: the PyPI package
  (`pip install agentic-ledger`), the Docker image
  (`ghcr.io/shekharbhardwaj/agentic-ledger`), and your data schema.
  What renames:

  | 0.3.x | 0.4.0 |
  |---|---|
  | `python -m agentledger.proxy` | `python -m agenticledger.proxy` |
  | `agentledger run` / `agentledger mcp` | `agenticledger run` / `agenticledger mcp` |
  | `AGENTLEDGER_*` env vars | `AGENTICLEDGER_*` |
  | `x-agentledger-*` headers | `x-agenticledger-*` |
  | default DB `agentledger.db` (Docker: `/data/agentledger.db`) | `agenticledger.db` (Docker: `/data/agenticledger.db`) |
  | OTel service name `agentledger` | `agenticledger` |

  Migration: upgrade with `pip install -U agentic-ledger`, add `IC` to your
  env vars and headers, switch commands to `agenticledger`, and rename your
  existing database file (e.g. `mv agentledger.db agenticledger.db`) to keep
  your capture history. Old names stop working entirely — there are no
  compatibility aliases.

## [0.3.4] - 2026-07-27

### Added
- **Hardened, multi-arch Docker image.** The container now runs as a
  dedicated non-root user (uid 10001), is built for linux/amd64 and
  linux/arm64, and ships a `HEALTHCHECK` probing `/health`. A cold
  `docker build` from a plain checkout now works: when no wheel is present
  in `dist/`, the build installs the published release from PyPI (pin with
  `--build-arg AGENTLEDGER_VERSION=x.y.z`); CI exercises this path on every
  push.
- **Signed images with SBOM and provenance.** Release images are signed with
  Sigstore cosign (keyless — verifiable against the release workflow's
  GitHub Actions identity) and pushed with BuildKit SBOM + SLSA provenance
  attestations. Each GitHub release attaches a standalone SPDX SBOM of the
  image.
- **Docker Hub mirror.** When the `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN`
  repo secrets are configured, releases also push
  `docker.io/<username>/agentic-ledger` with the same digest as GHCR.
- **Deployment hardening guide** ([docs/deployment.md](docs/deployment.md)):
  enterprise mirrors (Artifactory/Nexus/CodeArtifact), signature and SBOM
  verification, TLS termination examples, auth keys, redaction/retention,
  bind-mount permissions for the non-root container, and an honest
  single-replica scaling stance.

- **Startup version banner.** The proxy prints `Agentic Ledger vX.Y.Z`,
  the upstream, and the dashboard URL on boot — a stale venv silently
  serving an old release was indistinguishable from a current one (a
  tester on a pre-0.3 install had no way to notice). The pip quick start
  now uses `pip install -U`, and Troubleshooting explains the
  "requirement already satisfied" trap.

### Changed
- **The Docker image is now `ghcr.io/shekharbhardwaj/agentic-ledger`**,
  matching the PyPI package name. The old `ghcr.io/shekharbhardwaj/agentledger`
  path stays frozen at 0.3.3 — update your pulls.

## [0.3.3] - 2026-07-26

### Added
- **Stdio transport for the MCP server** (`agentledger mcp`): newline-delimited
  JSON-RPC on stdin/stdout, sharing the exact tool dispatch with the HTTP
  endpoint. For clients that launch MCP servers as subprocesses (Claude
  Desktop command configs, Glama's inspection harness, Cursor stdio servers).
  Reads the proxy's database via AGENTLEDGER_DSN; diagnostics go to stderr so
  stdout stays protocol-clean.

## [0.3.2] - 2026-07-26

### Security
- Refreshed locked dependencies (uv.lock), clearing all open Dependabot
  alerts (starlette, urllib3, setuptools, pytest, idna).

### Added
- The classic dashboard links back to the new app ("New app →" in its
  header) — the reverse link already existed.
- **Loop Lens iterations click through to their session.** Iteration table
  rows and cost-chart bars open the underlying session in the Sessions view
  (new `session_id` on the per-iteration aggregates), matching the flag
  cards' drill-down.

## [0.3.1] - 2026-07-26

### Fixed
- Claude Code session detection now understands the claude-cli 2.x metadata
  format: `metadata.user_id` is a JSON blob (`{"device_id": …, "account_uuid":
  …, "session_id": …}`) rather than the 1.x `…_session_<uuid>` string, so real
  sessions were landing in the shared auto-`<date>` bucket. Both formats are
  recognized, and the 2.x `x-anthropic-billing-header: cc_version=…` system
  block is a new body-side fingerprint for `claude -p` (sdk-cli) traffic,
  whose system prompt no longer opens with "You are Claude Code".
- Utility-call classification no longer swallows main-loop calls with a
  user-shrunk `CLAUDE_CODE_MAX_OUTPUT_TOKENS`: small `max_tokens` alone
  (≤1024) used to exclude a call from loop inference (`step_index` null), but
  real claude-cli 2.x main calls send 32k–64k by default and as little as the
  user configures. Utility now means a near-zero probe (`max_tokens` ≤ 8,
  e.g. the startup "quota" ping) or a haiku-class model at ≤1024 tokens
  (title/summary housekeeping) — all shapes verified against captured
  claude-cli 2.1.220 traffic.

## [0.3.0.post1] - 2026-07-26

Metadata-only post-release: corrects the MCP registry ownership marker's
namespace casing in the package README (no code changes).

## [0.3.0] - 2026-07-26

The agentic-loop release. Consolidates the 0.3.0 pre-release line
(alpha.1 through beta.1, all detailed below) into the first stable release
under the Agentic Ledger name. Headlines:

- **Loop engine** — threads, runs, iterations, and stuck-loop detection
  inferred from raw traffic, with an in-path circuit breaker.
- **Loop Lens web app** at `/` — runs, cost per iteration, flag explanations,
  Flow DAG, and a Trace waterfall built from real parent links.
- **Costs you can bill against** — cache-aware pricing per provider
  convention, gateway-tolerant model matching, loud warnings for unpriced
  models.
- **`agentledger run`** — the observable, budgeted loop runner, with
  completion promises and a morning-report webhook.
- **Zero-config Claude Code support** and OTLP ingest for OTel-native tools;
  fourteen framework guides under docs/integrations/.

### Added
- Per-framework integration guides for all fourteen supported tools under
  docs/integrations/ with an index and an OTLP protocol note (JSON encoding;
  Collector bridge snippet for protobuf-only Python SDKs). Initially:
  guides for opencode, LangGraph/LangChain, and the OpenAI Agents
  SDK (docs/integrations/), plus an MCP registry manifest (server.json) as a
  PyPI package listing with the ownership marker in the README; the release
  workflow re-publishes the registry listing on every tag via GitHub OIDC.

## [0.3.0-beta.1] - 2026-07-26

### Added
- **Gateway-tolerant pricing + unpriced-model visibility.** Model-id matching
  now unifies dots and dashes, so OpenRouter (`anthropic/claude-3.5-sonnet`),
  Bedrock (`us.anthropic.claude-3-5-sonnet-20241022-v2:0`), and dated ids all
  price at the underlying model's rate. Unknown models log one loud warning
  (with the exact `AGENTLEDGER_PRICING` override to add) instead of silently
  recording unknown cost forever. Table refreshed: GPT-5 family, Claude
  4.5-generation models, Gemini 2.5 Flash, and o3's mid-2025 reprice.

## [0.3.0-alpha.4] - 2026-07-26

### Added
- **Flow + Trace in the web app — full parity, and the app is now the default.**
  The Sessions view gains a Calls / Flow / Trace switcher: Flow renders the
  agent handoff DAG (per-agent cost, calls, latency; cycles as dashed
  back-edges with counts), and Trace renders the waterfall with parent
  connectors from **real thread links** (`prev_action_id`) instead of the
  classic view's timestamp inference. `/` now serves the web app (falling back
  to the classic dashboard on source checkouts without a Node build);
  the classic dashboard moved to `/classic`; `/app` still works.
- **Loop-engine robustness.** (1) Claude Code's small housekeeping calls
  (session titles/summaries, identified by tiny `max_tokens` on detected
  claude-code traffic) are captured but excluded from loop inference — they
  were inflating step counts and resetting repeat-streak detection. (2)
  Context compaction is tolerated: a rewritten history carrying Claude Code's
  continuation marker re-links to its thread with an informational
  `context_compaction` flag instead of starting a phantom new thread.
  Flagged-call counts now include only problem flags (`repeat_tool_call`,
  `step_budget_exceeded`) — informational flags don't turn things amber.

## [0.3.0-alpha.3] - 2026-07-26

Alpha-tester feedback release — everything here came out of first-contact
dogfooding.

### Added
- **Flag drill-down.** New `GET /api/runs/{run_id}/flags` and a "Flags — what
  happened and why" section in the Loop Lens: each flagged call gets a
  plain-English explanation, the offending tool call and arguments, and an
  "Open session" jump into the Sessions view. Flag badges carry explanatory
  tooltips everywhere; `completion_promise` renders green (it's the good flag).
- **Call tiles show tools and interaction types.** Collapsed call cards show
  which tools the call issued, plus H2A / A2T / A2A / A2H indicators (human→agent,
  agent→tool, agent→agent handoff, agent→human) derived from captured data.
- **Abstract raccoon mark** in the web app's top bar and favicon — inline SVG,
  theme-aware, no image assets.
- **Fresh-install CI job**: builds the wheel, installs it with `--pre` into a
  clean venv, boots the proxy, and checks `/health` and `/app` — the exact
  first-contact path that broke in alpha.1.
- **Troubleshooting section** in the README (Rosetta/arch mismatch, port
  conflicts, expired OAuth, source installs without the web-app build).

## [0.3.0-alpha.2] - 2026-07-26

### Fixed
- **Fresh `pip install --pre` was broken.** `--pre` applies to dependency
  resolution too, so the unbounded `httpx>=0.27` requirement pulled httpx's
  experimental `1.0.dev3` build, which removes `AsyncClient` and crashed the
  proxy at startup. httpx is now capped below its 1.0 dev builds
  (`<1.0.dev0` — PEP 440 orders `1.0.devN` before `1.0`, so a plain `<1.0`
  cap would not have excluded them under `--pre`).

## [0.3.0-alpha.1] - 2026-07-25

### Upgrade notes
- **Costs for cache-heavy traffic (e.g. Claude Code) are now accurate.** Prompt-cache
  reads/writes were previously ignored, so `tokens_in` could reflect under 1% of the
  real context and `cost_usd` was significantly under-reported — which also meant
  budgets and alerts under-enforced. Newly captured calls will show higher, correct
  costs. Three new columns are added automatically: `cache_read_tokens`,
  `cache_write_tokens`, `thinking`.

### Added
- **Prompt-cache accounting.** Anthropic `cache_read_input_tokens` /
  `cache_creation_input_tokens` (native and via LiteLLM) and OpenAI
  `prompt_tokens_details.cached_tokens` / Responses `input_tokens_details.cached_tokens`
  are captured, stored, and priced with the correct provider convention (Anthropic:
  reads 0.1×, writes 1.25× on top of input; OpenAI: cached subset re-billed at 0.5×).
  Pricing overrides accept an extended `[input, output, cache_read, cache_write]` form.
- **Extended-thinking capture.** Anthropic `thinking` blocks (streaming
  `thinking_delta` and non-streaming) are stored in a new `thinking` field, covered by
  capture levels and redaction like all other content.
- **OpenAI Responses API streaming capture.** `response.*` SSE events (OpenAI Agents
  SDK et al.) are now reconstructed from the terminal `response.completed` /
  `response.incomplete` / `response.failed` event — previously they were misrouted to
  the Anthropic reconstructor and captured as an empty response.
- **Errored and interrupted streams are captured.** Streaming calls that return a
  non-200 are recorded with the upstream status and error body; client disconnects
  mid-stream record a partial capture (`error_detail: partial: client disconnected…`);
  mid-stream provider error events (e.g. Anthropic `overloaded_error` after a 200) are
  surfaced as `stream_error: …` instead of posing as clean calls.

- **`count_tokens` capture.** `POST /v1/messages/count_tokens` is now recorded
  (previously it was forwarded by the catch-all but invisible in the ledger). Captured
  calls are marked `stop_reason="count_tokens"` with the counted value in `content`,
  carry zero cost and no `tokens_in`/`tokens_out` — so session cost/token aggregates
  are unaffected — and are exempt from rate-limit and budget enforcement (the
  endpoint is free).
- **Zero-config agent detection.** Well-known clients are fingerprinted when no
  `x-agentledger-*` headers are present: Claude Code traffic is tagged
  `framework=claude-code` / `agent_name=claude-code` and grouped under its **real
  session UUID** (extracted from `metadata.user_id`, the same id `claude --resume`
  shows) instead of the shared `auto-<date>` bucket. LiteLLM clients are tagged
  `framework=litellm`. Explicit headers always win. New `framework` column and
  `x-agentledger-framework` header.

- **Loop engine (v1).** Raw traffic is stitched into agentic structure with no
  client cooperation:
  - *ReAct threads* — message-chain prefix matching links calls into threads with
    `thread_id`, `step_index`, `turn_index`, and `prev_action_id` columns.
  - *Runs* — `x-agentledger-run-id`/`x-agentledger-iteration` headers, or automatic
    grouping of fresh-context loop iterations (new session, same system-prompt hash,
    within `AGENTLEDGER_LOOP_RUN_GAP_SECONDS`) — the Ralph-loop pattern. New
    `GET /api/runs` aggregation endpoint.
  - *Stuck-loop detection* — consecutive identical tool calls
    (`AGENTLEDGER_LOOP_REPEAT_THRESHOLD`, default 3) and step budgets
    (`AGENTLEDGER_LOOP_MAX_STEPS`) raise `loop_flags` on the call, fire a
    `loop_flag` webhook alert, and — with `AGENTLEDGER_LOOP_ACTION=block` — return
    HTTP 429 (`loop_detected`) before the next call burns more budget.
  - *Completion promises* — `AGENTLEDGER_COMPLETION_PROMISE` (regex) flags the
    response that declares a loop done; `GET /api/runs/{run_id}` derives run
    status (`running` / `flagged` / `complete`) for loop runners to poll.
  - *Path-segment attribution* — `/r/<run_id>/<iteration>/v1/...` base URLs tag
    calls for clients that can't send custom headers.
- **`agentledger run` loop runner (new CLI).** Wraps any agent command in an
  observable, budgeted Ralph-style loop: per-iteration base-URL attribution,
  stops on completion promise / `--budget` USD ceiling / `--max-iterations`,
  prints an end-of-run cost summary. Installed as the `agentledger` console
  script.
- **MCP run tools.** `list_runs` and `get_run_status(run_id)` join the MCP
  server, so agents can inspect their own loops and self-terminate.
- **Derived tool executions.** The proxy pairs every tool call issued by call N
  with the result fed back in call N+1, yielding a `tool_executions` table with
  tool name, arguments, wall-clock latency (the gap between the calls), and
  error status (from Anthropic `is_error`). Served at
  `GET /api/sessions/{session_id}/tools`.
- **OTLP ingest.** `POST /v1/traces` accepts the OTLP/HTTP JSON encoding and
  maps GenAI-semconv spans into ledger calls (model, tokens, cost, session from
  `gen_ai.conversation.id`, agent, framework from `service.name`, error status)
  with deterministic ids so re-exported batches never duplicate. Unlocks Gemini
  CLI, Codex `[otel]`, AutoGen/AG2, Pydantic AI, and Vercel AI SDK with one env
  var; `/v1/logs` + `/v1/metrics` are acknowledged. Honors `AGENTLEDGER_INGEST_KEY`.
- **BMAD-METHOD detection + guide.** BMAD persona prompts are fingerprinted:
  calls tagged `framework=bmad` with `agent_name=bmad:sm|dev|qa|architect|analyst|pm|po|ux`
  (data-driven table in detect.py). New docs/integrations/bmad.md and
  docs/integrations/openclaw.md recipes.
- **New web app at `/app` (React SPA).** Loop Lens — runs with status badges,
  a cost-per-iteration chart, and per-iteration breakdowns (calls, tokens,
  cache reads, flags, errors, via new `GET /api/runs/{run_id}/iterations`) —
  plus a Sessions browser with expandable call cards (response, thinking, tool
  calls, cache tokens, loop flags) and live WebSocket updates. Built from
  `dashboard-app/` (Vite + React), shipped inside the wheel; source installs
  without the build keep the classic dashboard at `/`. The SPA attaches the
  api key to its requests (the classic dashboard's fetches didn't).

### Changed
- The request body is parsed once per call instead of two-to-three times — a real
  saving on multi-megabyte coding-agent contexts.

## [0.2.0] - 2026-06-19

### Upgrade notes
- **Postgres:** on first connect, `session_id` is migrated in place from `UUID` to `TEXT`
  (`ALTER COLUMN`). This is automatic and safe — no action required — but it is a schema change.
- **Audit log is on by default:** a new `audit_log` table is created and a row is written for
  each sensitive read/export/delete. Set `AGENTLEDGER_AUDIT_LOG=0` to disable.
- **Costs for `*-mini`/`*-nano` models are now correct** (previously over-reported, e.g.
  `gpt-4o-mini` was billed at `gpt-4o` rates). Newly captured costs will be lower/accurate.

### Security
- **The live-events WebSocket (`/ws`) now requires auth.** When `AGENTLEDGER_API_KEY`
  is set, `/ws` accepts the same credentials as the dashboard and API (master key or
  API token via `?api_key=`/`?token=`, `Authorization: Bearer`, or
  `x-agentledger-token`) and closes unauthenticated connects with code 1008.
  Previously any client could connect and observe live call metadata (action ids,
  session ids, status codes). The dashboard forwards its page credential to the
  socket automatically.
- Optional **proxy-ingest key** (`AGENTLEDGER_INGEST_KEY`): when set, the proxy only
  forwards requests that carry a matching `x-agentledger-ingest-key`, closing the open
  relay. Off by default to preserve the zero-config quickstart, with a loud startup
  warning when unset. The key (and the dashboard `x-agentledger-api-key`) are stripped
  before forwarding upstream.
- API key comparison is now constant-time (`hmac.compare_digest`), removing a timing
  oracle that could leak the key.
- Compliance export integrity is now honest about its guarantee. The default remains a
  SHA-256 **checksum** (catches corruption, not tampering — anyone who edits the calls
  can recompute it). Set `AGENTLEDGER_EXPORT_HMAC_KEY` to emit a tamper-evident keyed
  `hmac-sha256` tag instead. README/docs wording corrected (no longer calls the default
  checksum a "signed" trail).

### Added
- **Audit log.** Records who did what to which target — session views, searches, exports,
  deletes, token create/revoke, and erasure — with the acting principal (master / token /
  open, role, name) and client IP. Viewable at `GET /api/audit` (admin). On by default;
  `AGENTLEDGER_AUDIT_LOG=0` disables it.
- **Right-to-erasure.** `DELETE /api/users/{user_id}` (admin) deletes all captured calls for
  a user (`Store.delete_user` on SQLite and Postgres) and records the action in the audit log.
- **Data retention / TTL.** `AGENTLEDGER_RETENTION_DAYS` runs a background worker that
  periodically deletes captured calls older than the configured window (new
  `Store.purge_older_than` on SQLite and Postgres). Unset = keep forever.
- **Data governance — capture levels & redaction.** `AGENTLEDGER_CAPTURE_LEVEL=metadata`
  stores only metrics/metadata (model, tokens, cost, latency, agent, status) and drops
  prompts, responses, and tools. `AGENTLEDGER_REDACT` (`all` or a comma list of
  `email,ssn,credit_card,ip,api_key`) plus `AGENTLEDGER_REDACT_PATTERNS` (custom regexes)
  replace PII/secrets with `[REDACTED:<label>]` before anything is stored, traced, or
  broadcast. Governance transforms only the captured copy — the agent always receives the
  real, unmodified upstream response. (In async mode, redaction runs off the hot path.)
- **Async ingestion (opt-in)** via `AGENTLEDGER_ASYNC_CAPTURE`: post-call persistence
  (store write, OTel span, dashboard broadcast, alerts) runs on a bounded background
  worker so it never adds latency to the agent's call. When the queue is full (default
  10000, `AGENTLEDGER_CAPTURE_QUEUE_MAX`) load is shed and counted rather than blocking.
  Default off — sync mode keeps read-after-write; async mode is eventually consistent.
- **`/metrics`** Prometheus endpoint: captures persisted/dropped (counters), capture queue
  depth, and whether async capture is enabled. Low-cardinality (no per-session labels).
- **Scoped, role-based API tokens** (`viewer` < `editor` < `admin`) as an alternative to
  sharing the master key. Tokens are random secrets shown once at creation; only their
  SHA-256 hash is stored, and each can be given an expiry or revoked. Managed via
  `POST/GET/DELETE /api/tokens` (admin only); presented as `Authorization: Bearer`,
  `x-agentledger-token`, or `?token=`. Read endpoints require `viewer`, session delete
  requires `editor`, token management requires `admin`. Auth is enforced only when
  `AGENTLEDGER_API_KEY` is set (the master key grants `admin` and bootstraps tokens).
- `/readyz` readiness probe (runs a store `SELECT 1`; returns 503 when the store is
  unreachable) so load balancers and k8s can gate traffic. `/health` remains a pure
  liveness check that never touches the store.
- A `capture_dropped` counter: when a call is served upstream but its record can't be
  persisted, the proxy still fails open, but the loss is now logged at WARNING and
  counted (surfaced via `/readyz`) instead of being silently swallowed.

- Comprehensive automated test suite (`tests/`) with ~280 tests covering request/response
  normalization, streaming SSE reconstruction, pricing, rate limiting, budgets, the storage
  layer, the proxy request path, compliance export, the MCP server, and webhook alerts.
- Shared pytest harness (`tests/conftest.py`) with a mock-upstream proxy fixture and
  provider wire-format builders — tests are fully offline and deterministic.
- CI now runs `ruff` linting and `pytest` with coverage (gated at 70%) across Python
  3.10 / 3.11 / 3.12.
- CodeQL security scanning and Dependabot dependency updates.
- Community health files: `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`,
  pull-request template, and issue templates.
- `ruff` configuration and a `[dev]` tooling extra (`pytest-cov`, `ruff`).

### Fixed
- **Postgres data loss:** the production Postgres backend typed `session_id` as `UUID`
  and cast every id with `uuid.UUID(...)`. Agent session ids are arbitrary strings — the
  proxy mints `auto-<date>` when no header is supplied, and users pass human-readable run
  names — so any non-UUID session id raised and, because the proxy save path is fail-open,
  was **silently dropped**. `session_id` is now `TEXT` (matching SQLite); existing databases
  are migrated in place on connect (`ALTER COLUMN session_id TYPE TEXT`). Added a Postgres
  regression test suite (runs in CI against a Postgres service; skipped locally without one).
- **Cost computation:** `compute_cost` now matches the longest (most specific) pricing
  pattern instead of the first substring match. Previously `gpt-4o-mini`, `o1-mini`,
  `o3-mini`, `gpt-4.1-mini`, and `gpt-4.1-nano` were each priced at their parent model's
  (much higher) rate — e.g. `gpt-4o-mini` was billed at `gpt-4o` rates (~16× too high on
  input). Captured costs for these models are now correct.

### Changed
- Rate-limiter memory is now bounded: idle per-session/agent/user windows are evicted as
  they age out, with a sweep guarding against pathological key cardinality. Corrected the
  docstring that overclaimed cross-process safety (limits are enforced per process).
- Stopped tracking the runtime SQLite database (`agentledger.db`) in git and added `*.db`
  to `.gitignore`. The database is a runtime artifact and may contain captured prompt data.

<!--
## [0.1.7] - YYYY-MM-DD
Older releases predate this changelog. See the GitHub Releases page for history:
https://github.com/ShekharBhardwaj/AgenticLedger/releases
-->

[Unreleased]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.19.0...HEAD
[0.19.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.18.0...v0.19.0
[0.18.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.13.1...v0.14.0
[0.13.1]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.13.0...v0.13.1
[0.13.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.9.3...v0.10.0
[0.9.3]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.9.2...v0.9.3
[0.9.2]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.9.1...v0.9.2
[0.9.1]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.8.2...v0.9.0
[0.8.2]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.8.1...v0.8.2
[0.8.1]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.7.0...v0.8.0
[0.3.0.post1]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.3.0...v0.3.0.post1
[0.3.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.2.0...v0.3.0
[0.3.0-beta.1]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.3.0-alpha.4...v0.3.0-beta.1
[0.3.0-alpha.4]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.3.0-alpha.3...v0.3.0-alpha.4
[0.3.0-alpha.3]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.3.0-alpha.2...v0.3.0-alpha.3
[0.3.0-alpha.2]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.3.0-alpha.1...v0.3.0-alpha.2
[0.3.0-alpha.1]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.2.0...v0.3.0-alpha.1
[0.2.0]: https://github.com/ShekharBhardwaj/AgenticLedger/compare/v0.1.7...v0.2.0
