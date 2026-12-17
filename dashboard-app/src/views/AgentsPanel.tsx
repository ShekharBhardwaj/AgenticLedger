import { useEffect, useState } from "react";
import { del, get, post } from "../api";
import "./governance.css";

interface Agent { id: string; tools: string[]; resources?: string[]; prompts?: string[]; handoffs: string[]; receives: boolean }
interface Credential { agent: string; token_id: string; expires_at: number }
interface Registry { agents: Agent[]; enabled: boolean; preview_only: boolean; credentials: Credential[] }
interface Decision { allowed: boolean; stopped: boolean }

function Credentials({ agent, cards, setCards }: {
  agent: string; cards: Credential[]; setCards: React.Dispatch<React.SetStateAction<Credential[]>>;
}) {
  const [issued, setIssued] = useState<(Credential & { token: string })>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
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
        const { token, ...card } = await post<Credential & { token: string }>(
          "/api/agents/" + agent + "/credentials", { hours: 24 });
        setCards(current => [card, ...current]);
        setIssued({ ...card, token });
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Credential update failed.");
    } finally { setBusy(false); }
  }
  return <details onToggle={e => { if (!e.currentTarget.open) setIssued(undefined); }}>
    <summary>Manage credentials for {agent}</summary>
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
      <span>Expires {new Date(card.expires_at * 1000).toLocaleString()}</span>
      <button className="link-btn" disabled={busy} onClick={() => change(card.token_id)}>Revoke</button>
    </div>)}
  </details>;
}

function Permissions({ registry }: { registry: Registry }) {
  const [cards, setCards] = useState(registry.credentials);
  const [name, setName] = useState(registry.agents[0].id);
  const [kind, setKind] = useState("tool");
  const tools = [...new Set(registry.agents.flatMap(a => a.tools))].sort();
  const peers = registry.agents.filter(a => a.receives).map(a => a.id);
  const [target, setTarget] = useState(tools[0] ?? "");
  const [decision, setDecision] = useState<Decision>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const agent = registry.agents.find(a => a.id === name)!;
  const choices: Record<string, string[]> = {
    tool: tools, handoff: peers,
    resource: [...new Set(registry.agents.flatMap(a => a.resources ?? []))].sort(),
    prompt: [...new Set(registry.agents.flatMap(a => a.prompts ?? []))].sort(),
  };
  const labels: Record<string, string> = { tool: "Tool", resource: "Resource", prompt: "Prompt", handoff: "Recipient" };
  const targets = choices[kind];
  async function preview() {
    setBusy(true);
    setError("");
    setDecision(undefined);
    try { setDecision(await post<Decision>("/api/agents/" + name + "/preview", { kind, target })); }
    catch (e) { setError(e instanceof Error ? e.message : "Unable to check permission."); }
    finally { setBusy(false); }
  }
  return <>
    <p>{registry.preview_only ? "Demo · Preview only. " : ""}Check an agent’s permissions without running a tool or sending a message.</p>
    <div className="governance-actions">
      <label>Agent <select disabled={busy} value={name} onChange={e => { setName(e.target.value); setDecision(undefined); }}>
        {registry.agents.map(a => <option key={a.id}>{a.id}</option>)}
      </select></label>
      <label>Action <select disabled={busy} value={kind} onChange={e => {
        setKind(e.target.value); setTarget(choices[e.target.value][0] ?? ""); setDecision(undefined);
      }}>
        <option value="tool">Call a tool</option><option value="resource">Read a resource</option>
        <option value="prompt">Get a prompt</option><option value="handoff">Send a handoff</option>
      </select></label>
      <label>{labels[kind]} <select disabled={busy || !target} value={target}
        onChange={e => { setTarget(e.target.value); setDecision(undefined); }}>
        {targets.length ? targets.map(v => <option key={v}>{v}</option>) : <option value="">None configured</option>}
      </select></label>
      <button className="compare-primary" disabled={busy || !target} onClick={preview}>Check permission</button>
    </div>
    {decision && <p role="status"><b>{decision.allowed ? "Allowed" : "Denied"}</b> · {name} {decision.allowed ?
      "has permission for" : "has no permission for"} {target}.{decision.stopped && " The operator stop blocks all execution."}</p>}
    {error && <p role="alert">{error}</p>}
    <div className="approval-review">
      <b>{name}</b>
      <div>Allowed tools · {agent.tools.join(", ") || "None"}</div>
      <div>Readable resources · {agent.resources?.join(", ") || "None"}</div>
      <div>Allowed prompts · {agent.prompts?.join(", ") || "None"}</div>
      <div>Can send to · {agent.handoffs.join(", ") || "Nobody"}</div>
      {registry.enabled && <Credentials key={name} agent={name} cards={cards} setCards={setCards} />}
    </div>
  </>;
}

export default function AgentsPanel() {
  const [registry, setRegistry] = useState<Registry>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    get<Registry>("/api/agents", controller.signal).then(setRegistry)
      .catch(e => { if (!controller.signal.aborted) setError(e.message); });
    return () => controller.abort();
  }, []);
  return <section className="governance agent-permissions" aria-label="Agent permissions">
    <div className="section-title">Agent permissions</div>
    {error && <p role="alert">{error}</p>}
    {registry && (registry.agents.length ? <Permissions registry={registry} /> :
      <p className="muted">Agent execution is off. Configure agents, MCP tools and handoffs in the ledger configuration file.</p>)}
  </section>;
}
