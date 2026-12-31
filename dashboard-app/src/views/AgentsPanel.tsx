import { useEffect, useState } from "react";
import { del, get, post } from "../api";
import "./governance.css";

interface Agent { id: string; tools: string[]; resources?: string[]; prompts?: string[]; handoffs: string[]; receives: boolean; people?: string[] }
interface Credential {
  agent: string; token_id: string; expires_at: number; roles?: string[]; attributes?: Record<string, unknown>;
}
interface Server {
  id: string; local: boolean; encrypted: boolean; timeout_seconds: number;
  sessions?: boolean; session_minutes?: number | null;
  transport?: "http" | "command" | "openapi"; operations?: number; skipped?: { operation: string; reason: string }[];
}
// A tool whose definition is not the one that was accepted: what it said before and what it says now.
interface ToolChange {
  server: string; tool: string; reason: string; why: string; since: number; hash: string; held: boolean;
  before: Record<string, unknown> | null; after: Record<string, unknown>;
}
interface Limit {
  agent?: string; tool?: string; per_minute?: number; per_hour?: number; per_day?: number; repeats?: number;
}
interface Guardrails {
  mode: "enforce" | "observe" | "off"; sensitive: string; restore: boolean; kinds: string[]; deny_terms: number;
  tool_results: string; tool_arguments: string; injection: string; counts: Record<string, number>;
}
// A session the gateway keeps open with a tool server. The reference is the ledger's own: it is not
// the ID the agent holds, and not the tool server's.
interface OpenSession {
  ref: string; agent: string; issuer: string; server: string; opened_at: number; last_used_at: number;
  calls: number; busy: boolean;
}
type AttributeType = "string" | "number" | "boolean" | "strings";
interface Issuer { id: string; issuer: string; audience: string; keys: "file" | "address"; roles_claim: string }
// How access is decided: the configuration's own lists, a policy file, or a policy file on trial.
interface Policy {
  mode: "lists" | "enforce" | "log_only"; rules: { id: string; effect: "permit" | "forbid" }[];
  roles: string[]; attributes: Record<string, AttributeType>; issuers: Issuer[]; differences: number;
}
interface Registry {
  agents: Agent[]; servers?: Server[]; enabled: boolean; preview_only: boolean; credentials: Credential[];
  policy?: Policy; sessions?: OpenSession[]; sessions_per_agent?: number;
  can_reload?: boolean; tool_changes?: ToolChange[]; pin_tools?: "off" | "warn" | "block"; limits?: Limit[];
}
interface Verdict { allowed: boolean; reason: string | null; rules: string[]; errors: string[] }
interface Decision extends Verdict { stopped: boolean; mode?: Policy["mode"]; rules_would?: Verdict }

const NO_POLICY: Policy = { mode: "lists", rules: [], roles: [], attributes: {}, issuers: [], differences: 0 };
const TYPE_HINT: Record<AttributeType, string> = {
  string: "text", number: "a whole number", boolean: "true or false", strings: "names, separated by commas",
};

// The typed values the ledger expects, from what was typed. Empty fields are left out.
function typedAttributes(types: Policy["attributes"], raw: Record<string, string>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [name, type] of Object.entries(types)) {
    const text = (raw[name] ?? "").trim();
    if (!text) continue;
    if (type === "number") {
      if (!/^-?\d+$/.test(text)) throw new Error(`${name} must be a whole number.`);
      out[name] = Number(text);
    } else if (type === "boolean") {
      if (text !== "true" && text !== "false") throw new Error(`${name} must be true or false.`);
      out[name] = text === "true";
    } else if (type === "strings") out[name] = text.split(",").map(v => v.trim()).filter(Boolean);
    else out[name] = text;
  }
  return out;
}

// Why a call was decided the way it was, in the same words the timeline and the report use.
function why(verdict: Verdict): string {
  const rules = verdict.rules.filter(name => name !== "grants");
  if (verdict.errors.length) return ` The rule ${verdict.errors.join(", ")} could not be evaluated with these inputs, so nothing is allowed.`;
  if (verdict.reason === "unsafe_arguments") return " An argument name starts with two underscores, which the rules must never see.";
  if (verdict.reason === "forbidden") return ` The rule ${rules.join(", ")} forbids it.`;
  if (verdict.allowed && rules.length) return ` Decided by the rule ${rules.join(", ")}.`;
  if (!verdict.allowed && verdict.rules.length === 0) return " No rule permits it.";
  return "";
}

function Entitlements({ policy, roles, setRoles, values, setValues, disabled }: {
  policy: Policy; roles: string[]; setRoles: (roles: string[]) => void;
  values: Record<string, string>; setValues: (values: Record<string, string>) => void; disabled: boolean;
}) {
  const names = Object.keys(policy.attributes);
  if (!policy.roles.length && !names.length) return null;
  return <>
    {!!policy.roles.length && <fieldset className="agent-entitlements" disabled={disabled}>
      <legend>Roles</legend>
      {policy.roles.map(role => <label key={role}>
        <input type="checkbox" checked={roles.includes(role)}
          onChange={e => setRoles(e.target.checked ? [...roles, role] : roles.filter(r => r !== role))} /> {role}
      </label>)}
    </fieldset>}
    {names.map(name => <label key={name}>Attribute {name} <span className="muted">({TYPE_HINT[policy.attributes[name]]})</span>
      <input disabled={disabled} value={values[name] ?? ""}
        onChange={e => setValues({ ...values, [name]: e.target.value })} />
    </label>)}
  </>;
}

function carried(card: Credential): string {
  const parts = [...(card.roles ?? []), ...Object.entries(card.attributes ?? {}).map(([k, v]) => `${k} ${String(v)}`)];
  return parts.length ? parts.join(", ") : "";
}

function Credentials({ agent, cards, setCards, policy }: {
  agent: string; cards: Credential[]; setCards: React.Dispatch<React.SetStateAction<Credential[]>>; policy: Policy;
}) {
  const [issued, setIssued] = useState<(Credential & { token: string })>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [roles, setRoles] = useState<string[]>([]);
  const [values, setValues] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!issued) return;
    const timer = setTimeout(() => setIssued(undefined), 60000);
    return () => clearTimeout(timer);
  }, [issued]);
  async function change(id?: string) {
    if (id && !window.confirm("Revoke this credential immediately? The agent will need another key.")) return;
    setBusy(true);
    setError("");
    try {
      if (id) {
        await del("/api/tokens/" + id);
        setCards(current => current.filter(c => c.token_id !== id));
        if (issued?.token_id === id) setIssued(undefined);
      } else {
        const body: Record<string, unknown> = { hours: 24 };
        const attributes = typedAttributes(policy.attributes, values);
        if (roles.length) body.roles = roles;
        if (Object.keys(attributes).length) body.attributes = attributes;
        const { token, ...card } = await post<Credential & { token: string }>(
          "/api/agents/" + agent + "/credentials", body);
        setCards(current => [card, ...current]);
        setIssued({ ...card, token });
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Credential update failed.");
    } finally { setBusy(false); }
  }
  return <details onToggle={e => { if (!e.currentTarget.open) setIssued(undefined); }}>
    <summary>Manage credentials for {agent}</summary>
    {(!!policy.roles.length || !!Object.keys(policy.attributes).length) &&
      <p className="muted">Roles and attributes are fixed when a credential is made. To change them, issue a new one.</p>}
    <div className="agent-check-inputs">
      <Entitlements policy={policy} roles={roles} setRoles={setRoles} values={values} setValues={setValues}
        disabled={busy || !!issued} />
    </div>
    <button className="link-btn" disabled={busy || !!issued} onClick={() => change()}>Issue 24-hour credential</button>
    {issued && <div className="approval-review">
      <label>Save this bearer token now. It disappears in one minute.
        <input readOnly value={issued.token} onFocus={e => e.target.select()} />
      </label>
      <button className="link-btn" onClick={() => setIssued(undefined)}>Hide token</button>
    </div>}
    {error && <p role="alert">{error}</p>}
    {cards.filter(c => c.agent === agent).map(card => <div className="governance-actions" key={card.token_id}>
      <code>{card.token_id}</code>
      {carried(card) && <span>{carried(card)}</span>}
      <span>Expires {new Date(card.expires_at * 1000).toLocaleString()}</span>
      <button className="link-btn" disabled={busy} onClick={() => change(card.token_id)}>Revoke</button>
    </div>)}
  </details>;
}

const DECIDED_BY: Record<Policy["mode"], string> = {
  lists: "",
  enforce: "The policy file decides who may do what. A call is refused unless a rule permits it, and a rule that forbids always wins.",
  log_only: "The lists in the configuration decide. The policy file is on trial: its answer is worked out for every call and compared, and it changes nothing yet.",
};

function Permissions({ registry }: { registry: Registry }) {
  const policy = registry.policy ?? NO_POLICY;
  const enforced = policy.mode === "enforce";
  const [cards, setCards] = useState(registry.credentials);
  // "team:" before a name marks a caller an identity service vouches for.
  const [name, setName] = useState(registry.agents[0]?.id ?? ":" + policy.issuers[0].id);
  const [subject, setSubject] = useState("");
  const [kind, setKind] = useState("tool");
  const tools = [...new Set(registry.agents.flatMap(a => a.tools))].sort();
  const peers = registry.agents.filter(a => a.receives).map(a => a.id);
  const [target, setTarget] = useState(tools[0] ?? "");
  const [roles, setRoles] = useState<string[]>([]);
  const [values, setValues] = useState<Record<string, string>>({});
  const [sample, setSample] = useState("");
  const [decision, setDecision] = useState<Decision>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const outside = name.startsWith(":") ? name.slice(1) : "";
  const who = outside ? subject.trim() : name;
  const agent = registry.agents.find(a => a.id === name);
  const choices: Record<string, string[]> = {
    tool: tools, handoff: peers,
    resource: [...new Set(registry.agents.flatMap(a => a.resources ?? []))].sort(),
    prompt: [...new Set(registry.agents.flatMap(a => a.prompts ?? []))].sort(),
  };
  const labels: Record<string, string> = { tool: "Tool", resource: "Resource", prompt: "Prompt", handoff: "Recipient" };
  // With a policy file in force there is no list of tools to pick from, so the target is typed.
  const typed = enforced && kind !== "handoff";
  const targets = choices[kind];
  const takesArguments = policy.mode !== "lists" && (kind === "tool" || kind === "prompt");
  const reset = () => setDecision(undefined);
  async function preview() {
    setBusy(true);
    setError("");
    setDecision(undefined);
    try {
      const body: Record<string, unknown> = { agent: who, kind, target: target.trim() };
      if (outside) body.issuer = outside;
      if (roles.length) body.roles = roles;
      const attributes = typedAttributes(policy.attributes, values);
      if (Object.keys(attributes).length) body.attributes = attributes;
      if (takesArguments && sample.trim()) {
        let parsed: unknown;
        try { parsed = JSON.parse(sample); } catch { throw new Error("The arguments are not valid JSON."); }
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("The arguments must be a JSON object, like {\"to\": \"dana@example.org\"}.");
        body.arguments = parsed;
      }
      setDecision(await post<Decision>("/api/agents/check", body));
    }
    catch (e) { setError(e instanceof Error ? e.message : "Unable to check permission."); }
    finally { setBusy(false); }
  }
  return <>
    <p>{registry.preview_only ? "Demo · Preview only. " : ""}Check an agent’s permissions without running a tool or sending a message.</p>
    {DECIDED_BY[policy.mode] && <p>{DECIDED_BY[policy.mode]}</p>}
    <div className="governance-actions">
      <label>Agent <select disabled={busy} value={name} onChange={e => { setName(e.target.value); reset(); }}>
        {registry.agents.map(a => <option key={a.id}>{a.id}</option>)}
        {policy.issuers.map(i => <option key={":" + i.id} value={":" + i.id}>A caller vouched for by {i.id}</option>)}
      </select></label>
      {outside && <label>Subject <input disabled={busy} value={subject} placeholder="the token's subject"
        onChange={e => { setSubject(e.target.value); reset(); }} /></label>}
      <label>Action <select disabled={busy} value={kind} onChange={e => {
        setKind(e.target.value);
        setTarget(enforced && e.target.value !== "handoff" ? "" : choices[e.target.value][0] ?? "");
        reset();
      }}>
        <option value="tool">Call a tool</option><option value="resource">Read a resource</option>
        <option value="prompt">Get a prompt</option><option value="handoff">Send a handoff</option>
      </select></label>
      {typed ? <label className="agent-target">{labels[kind]} <input disabled={busy} value={target}
        placeholder={kind === "resource" ? "server/address, like files/file:///handbook" : "server/name, like mail/send"}
        onChange={e => { setTarget(e.target.value); reset(); }} /></label> :
        <label>{labels[kind]} <select disabled={busy || !target} value={target}
          onChange={e => { setTarget(e.target.value); reset(); }}>
          {targets.length ? targets.map(v => <option key={v}>{v}</option>) : <option value="">None configured</option>}
        </select></label>}
    </div>
    {policy.mode !== "lists" && <div className="agent-check-inputs">
      <Entitlements policy={policy} roles={roles} setRoles={r => { setRoles(r); reset(); }}
        values={values} setValues={v => { setValues(v); reset(); }} disabled={busy} />
      {takesArguments && <label className="agent-arguments">Arguments, as JSON <span className="muted">(only needed when a rule reads them)</span>
        <textarea disabled={busy} rows={3} value={sample} placeholder={'{"to": "dana@example.org"}'}
          onChange={e => { setSample(e.target.value); reset(); }} />
      </label>}
    </div>}
    <button className="compare-primary" disabled={busy || !target.trim() || !who} onClick={preview}>Check permission</button>
    {decision && <p role="status"><b>{decision.allowed ? "Allowed" : "Denied"}</b> · {who} {decision.allowed ?
      "has permission for" : "has no permission for"} {target.trim()}.{why(decision)}
      {decision.rules_would && (decision.rules_would.allowed === decision.allowed
        ? " The policy file on trial agrees."
        : ` The policy file on trial would ${decision.rules_would.allowed ? "allow" : "refuse"} it.${why(decision.rules_would)}`)}
      {decision.stopped && " The operator stop blocks all execution."}</p>}
    {error && <p role="alert">{error}</p>}
    {agent && <div className="approval-review">
      <b>{name}</b>
      {enforced ? <div>What this agent may do depends on the roles and attributes of the credential it presents. Use the check above to try one.</div> : <>
        <div>Allowed tools · {agent.tools.join(", ") || "None"}</div>
        <div>Readable resources · {agent.resources?.join(", ") || "None"}</div>
        <div>Allowed prompts · {agent.prompts?.join(", ") || "None"}</div>
        <div>Can send to · {agent.handoffs.join(", ") || "Nobody"}</div>
      </>}
      {enforced && agent.receives && <div>Receives handoffs</div>}
      {!!agent.people?.length && <div>Can connect by signing in: {agent.people.map(p => p === "*" ? "everyone who can sign in" : p).join(", ")}</div>}
      {registry.enabled && <Credentials key={name} agent={name} cards={cards} setCards={setCards} policy={policy} />}
    </div>}
    {!!policy.rules.length && <div className="approval-review">
      <b>Rules in the policy file{policy.mode === "log_only" ? " (on trial)" : ""}</b>
      {policy.rules.map(rule => <div key={rule.id}>{rule.id} · {rule.effect === "forbid" ? "forbids" : "permits"}</div>)}
      {policy.mode === "log_only" && <div className="muted">
        {policy.differences === 0 ? "Since this ledger started, the lists and the rules have agreed on every call." :
          `Since this ledger started, the lists and the rules disagreed on ${policy.differences} ${policy.differences === 1 ? "call" : "calls"}. Each one is in the audit trail as agent_policy_differs.`}
      </div>}
    </div>}
    {!!policy.issuers.length && <div className="approval-review">
      <b>Identity services this ledger trusts</b>
      {policy.issuers.map(i => <div key={i.id}>
        {i.id} · {i.issuer} · tokens made for {i.audience} · keys from {i.keys === "file" ? "a local file" : "the service's key address"}
      </div>)}
    </div>}
    {!!registry.servers?.length && <div className="approval-review">
      <b>Tool servers</b>
      {registry.servers.map(server => <div key={server.id}>
        {server.id} · {server.transport === "command" ? "A program this ledger starts" :
          server.encrypted ? (server.local ? "Local, HTTPS" : "HTTPS") : "Local, not encrypted"}
        {server.transport === "openapi" && ` · ${server.operations} ${server.operations === 1 ? "tool" : "tools"} from an OpenAPI file`}
        {" "}· {server.timeout_seconds}-second limit for each call
        {server.sessions && ` · keeps a session open between calls, closed after ${server.session_minutes} ${server.session_minutes === 1 ? "minute" : "minutes"} unused`}
        {!!server.skipped?.length && <details><summary>{server.skipped.length} {server.skipped.length === 1 ? "operation" : "operations"} left out</summary>
          {server.skipped.map(s => <div key={s.operation} className="muted">{s.operation} · {s.reason}</div>)}</details>}
      </div>)}
      <div className="muted">One address reaches all of them, with the tools this agent may use: <code>{location.origin}/agents/mcp</code></div>
    </div>}
    <ToolChanges first={registry.tool_changes ?? []} mode={registry.pin_tools} />
    {!!registry.limits?.length && <div className="approval-review">
      <b>Limits on calls</b>
      {registry.limits.map((limit, i) => <div key={i}>{limitText(limit)}</div>)}
    </div>}
    {registry.servers?.some(server => server.sessions) && <OpenSessions first={registry.sessions ?? []}
      limit={registry.sessions_per_agent ?? 8} />}
  </>;
}

function limitText(limit: Limit): string {
  const parts = ([["per_minute", "a minute"], ["per_hour", "an hour"], ["per_day", "a day"]] as const)
    .filter(([key]) => limit[key] != null).map(([key, text]) => `${limit[key]} ${text}`);
  if (limit.repeats != null) parts.push(`${limit.repeats} identical ${limit.repeats === 1 ? "call" : "calls"} in ten minutes`);
  return `${limit.agent ? limit.agent : "Each agent"} · ${limit.tool ? limit.tool : "every tool"} · ${parts.join(", ")}`;
}

// A tool can say one thing on the day it is approved and another later. Each change waits here, with both
// texts side by side, until somebody accepts exactly the one they read.
function ToolChanges({ first, mode }: { first: ToolChange[]; mode?: string }) {
  const [changes, setChanges] = useState(first);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!mode || (mode === "off" && !changes.length)) return null;
  async function accept(change: ToolChange) {
    setBusy(true);
    setError("");
    try {
      await post("/api/agents/tools/accept", { server: change.server, tool: change.tool, hash: change.hash });
      setChanges(current => current.filter(c => c !== change));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to accept the definition.");
    } finally { setBusy(false); }
  }
  return <div className="approval-review" aria-label="Changed tool definitions">
    <b>Changed tool definitions</b>
    {!changes.length && <div className="muted">None. Every tool still describes itself the way it did when it was first seen.</div>}
    {error && <p role="alert">{error}</p>}
    {changes.map(change => <details key={change.server + "/" + change.tool} className="tool-change">
      <summary>{change.server}/{change.tool} · {change.held ? "held back from agents" : "still offered to agents"} · {change.why}</summary>
      <div className="tool-change-sides">
        <div><span className="muted">{change.before ? "Accepted before" : "Not accepted before"}</span>
          <pre className="activity-pre">{change.before ? JSON.stringify(change.before, null, 2) : "This is the first definition seen."}</pre></div>
        <div><span className="muted">Seen {new Date(change.since * 1000).toLocaleString()}</span>
          <pre className="activity-pre">{JSON.stringify(change.after, null, 2)}</pre></div>
      </div>
      <button className="link-btn" disabled={busy} onClick={() => accept(change)}>Accept this definition</button>
    </details>)}
  </div>;
}

const GUARD_MODE: Record<Guardrails["mode"], string> = {
  enforce: "On", observe: "On trial. They count what they would do and change nothing", off: "Off",
};

function GuardrailSummary() {
  const [guard, setGuard] = useState<Guardrails>();
  useEffect(() => {
    const controller = new AbortController();
    get<Guardrails>("/api/guardrails", controller.signal).then(setGuard).catch(() => { /* the panel stands without it */ });
    return () => controller.abort();
  }, []);
  if (!guard?.mode) return null;
  const counts = Object.entries(guard.counts ?? {});
  return <div className="approval-review" aria-label="Guardrails">
    <b>Guardrails for model calls and tools</b>
    <div>{GUARD_MODE[guard.mode]}.</div>
    {guard.mode === "off" ? <div className="muted">Set mode = "enforce" under [guardrails] in the settings file to keep secrets out of what models see.</div> : <>
      <div>Sensitive text · {guard.sensitive}{guard.sensitive === "mask" && guard.restore && ", and put back in the answer"} · {guard.kinds.join(", ")}</div>
      <div>Tool results · {guard.tool_results} · tool arguments · {guard.tool_arguments} · attempts to give orders · {guard.injection}</div>
      <div className="muted">{counts.length ? "Since this ledger started: " + counts.map(([k, n]) => `${k.replace(/_/g, " ")} ${n}`).join(", ") : "Nothing found since this ledger started."}</div>
    </>}
  </div>;
}

// Sessions kept open with tool servers, such as a browser that stays open between calls.
// Closing one here frees the tool server's side. Every call inside a session is still checked one by one.
function OpenSessions({ first, limit }: { first: OpenSession[]; limit: number }) {
  const [open, setOpen] = useState(first);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function act(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    try { await work(); }
    catch (e) { setError(e instanceof Error ? e.message : "Unable to update sessions."); }
    finally { setBusy(false); }
  }
  const refresh = () => act(async () => setOpen((await get<Registry>("/api/agents")).sessions ?? []));
  const close = (session: OpenSession) => {
    if (!window.confirm(`Close ${session.agent}'s session with ${session.server}? The tool server lets go of what it kept, such as an open page. The agent can start a new session.`)) return;
    return act(async () => {
      await del("/api/agents/sessions/" + session.ref);
      setOpen(current => current.filter(s => s.ref !== session.ref));
    });
  };
  const time = (seconds: number) => new Date(seconds * 1000).toLocaleTimeString();
  return <div className="approval-review" aria-label="Open sessions with tool servers">
    <b>Open sessions with tool servers</b>
    <div className="muted">Each agent may hold {limit} at once. A session saves no checks: every call in it is decided and recorded on its own.</div>
    {error && <p role="alert">{error}</p>}
    {open.length === 0 && <div>No session is open.</div>}
    {open.map(session => <div key={session.ref} className="agent-session">
      <span>
        {session.agent}{session.issuer !== "agenticledger" && `, vouched for by ${session.issuer}`}
        {" "}· server {session.server} · session <code>{session.ref}</code> · opened {time(session.opened_at)}
        {" "}· {session.calls} {session.calls === 1 ? "call" : "calls"}
        {" "}· {session.busy ? "a call is running now" : `last used ${time(session.last_used_at)}`}
      </span>
      <button className="link-btn" disabled={busy} onClick={() => close(session)}>Close session</button>
    </div>)}
    <button className="link-btn" disabled={busy} onClick={refresh}>Refresh</button>
  </div>;
}

type Named = { added?: string[]; removed?: string[]; changed?: string[] };
interface Reload { mark: string; applied: boolean; changes: { servers: Named; agents: Named; other: string[] } }

// The settings file may have changed since the ledger read it. The difference is shown first, and only
// exactly what was shown can be applied.
function SettingsFile({ onApplied }: { onApplied: () => void }) {
  const [seen, setSeen] = useState<Reload>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState("");
  async function ask(body: { apply?: string }) {
    setBusy(true);
    setError("");
    setDone("");
    try {
      const answer = await post<Reload>("/api/agents/reload", body);
      setSeen(answer.applied ? undefined : answer);
      if (answer.applied) { setDone("Applied. Calls that were running finish under the earlier settings."); onApplied(); }
    } catch (e) {
      setSeen(undefined);
      setError(e instanceof Error ? e.message : "Unable to read the settings file.");
    } finally { setBusy(false); }
  }
  const lines = seen ? [
    ...([["Tool servers", seen.changes.servers], ["Agents", seen.changes.agents]] as const).flatMap(([what, named]) =>
      (["added", "changed", "removed"] as const).filter(word => named[word]?.length).map(word => `${what} ${word}: ${named[word]!.join(", ")}`)),
    ...(seen.changes.other.length ? [`Other settings changed: ${seen.changes.other.join(", ")}`] : []),
  ] : [];
  return <div className="approval-review" role="group" aria-label="Settings file">
    <b>Settings file</b>
    <div className="muted">After you edit the agent settings or the rules file, apply them here without a restart.</div>
    {error && <p role="alert">{error}</p>}
    {done && <p role="status">{done}</p>}
    {seen && !lines.length && <p>Nothing changed since the ledger last read them.</p>}
    {lines.map(line => <div key={line}>{line}</div>)}
    <div className="governance-actions">
      <button className="link-btn" disabled={busy} onClick={() => ask({})}>Look for changes</button>
      {seen && !!lines.length && <button className="link-btn" disabled={busy} onClick={() => ask({ apply: seen.mark })}>Apply these changes</button>}
    </div>
  </div>;
}

export default function AgentsPanel() {
  const [registry, setRegistry] = useState<Registry>();
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    get<Registry>("/api/agents", controller.signal).then(setRegistry)
      .catch(e => { if (!controller.signal.aborted) setError(e.message); });
    return () => controller.abort();
  }, [version]);
  const callers = registry ? registry.agents.length + (registry.policy?.issuers.length ?? 0) : 0;
  return <section className="governance agent-permissions" aria-label="Agent permissions">
    {error && <p role="alert">{error}</p>}
    {registry && (callers ? <Permissions key={version} registry={registry} /> :
      <p className="muted">Agent execution is off. Configure agents, MCP tools and handoffs in the ledger configuration file, or turn the MCP servers you already have into settings with <code>agenticledger agents import</code>.</p>)}
    {registry?.can_reload && <SettingsFile onApplied={() => setVersion(v => v + 1)} />}
    {registry && <GuardrailSummary />}
  </section>;
}
