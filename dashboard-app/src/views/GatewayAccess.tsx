import { useEffect, useState } from "react";
import { del, get, post } from "../api";
import { Report } from "./gateway";

interface Card {
  token_id: string; role: string; name: string; revoked_at?: number; expires_at?: number;
  budget_daily?: number; allow_models?: string; deny_models?: string; allow_providers?: string; deny_providers?: string;
}

export default function GatewayAccess({ report }: { report: Report }) {
  const [cards, setCards] = useState<Card[]>();
  const [secret, setSecret] = useState<{ token: string; token_id: string }>();
  const [busy, setBusy] = useState(false);
  const [error, fail] = useState("");
  const [generation, refresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    get<Card[]>("/api/tokens", controller.signal)
      .then(rows => {
        if (!controller.signal.aborted) setCards(rows.filter(c => c.role === "ingest" && !c.revoked_at));
      })
      .catch(e => { if (!controller.signal.aborted) fail(e.message); });
    return () => controller.abort();
  }, [generation]);
  useEffect(() => {
    if (!secret) return;
    const timer = window.setTimeout(() => setSecret(undefined), 60000);
    return () => window.clearTimeout(timer);
  }, [secret]);

  async function update(form?: HTMLFormElement, card?: Card) {
    if (card && !confirm(`Revoke the key ending in ${card.token_id.slice(-6)} for ${card.name}? Clients using it will be refused immediately.`)) return;
    setBusy(true);
    fail("");
    try {
      if (card) {
        await del("/api/tokens/" + encodeURIComponent(card.token_id));
        if (secret?.token_id === card.token_id) setSecret(undefined);
      } else if (form) {
        const data = new FormData(form);
        const result = await post<{token: string; token_id: string}>("/api/tokens", {
          role: "ingest", name: String(data.get("team")).trim(),
          expires_in_days: Number(data.get("days")), budget_daily: data.get("budget") || undefined,
          allow_models: data.get("models") || undefined, allow_providers: data.get("provider") || undefined,
        });
        setSecret({ token: result.token, token_id: result.token_id });
        form.reset();
      }
      setCards(undefined);
      refresh(n => n + 1);
    } catch (e) { fail(e instanceof Error ? e.message : "Could not update this key."); }
    finally { setBusy(false); }
  }

  return <>
    <h3>Team keys</h3>
    <p>For <a href="#/overview">managed chat</a>, choose the exact team name listed on a route.
      Use this key as your app’s bearer token at <code>/ai/v1/chat/completions</code>. The gateway supplies the provider key.</p>
    <p>For pass-through traffic, send a team key in <code>x-agenticledger-ingest-key</code> alongside the provider credentials.
      It identifies the team for budgets and reporting. It cannot open the dashboard.</p>
    {!report.ingest_required && <p className="gw-warning">This relay accepts requests without a team key.
      Configure an ingest key before relying on team limits. <a href="#/settings/config?q=AGENTICLEDGER_INGEST_KEY">Ingest settings →</a></p>}
    {report.demo && <p>Demo keys work only in this temporary ledger.</p>}
    <form className="gw-box" onSubmit={e => { e.preventDefault(); void update(e.currentTarget); }}>
      <fieldset disabled={busy || !!secret || !cards}>
        <div className="gw-grid">
          <label>Team name<input name="team" required maxLength={100} placeholder="Support" /></label>
          <label>Expires in<select name="days" defaultValue="30">
            <option value="1">1 day</option><option value="7">7 days</option>
            <option value="30">30 days</option><option value="90">90 days</option>
          </select></label>
          <label>Daily budget in USD (optional)<input name="budget" type="number" min="0.01" step="0.01" placeholder="Use fleet budget" /></label>
          <label>Allowed provider<select name="provider">
            <option value="">All allowed by fleet</option><option value="openai">OpenAI</option>
            <option value="anthropic">Anthropic</option>
          </select></label>
        </div>
        <label>Allowed models (optional)<input name="models" placeholder="Comma-separated names or patterns" /></label>
        <p>Include the requested alias, target models and fallbacks. Leave empty to inherit fleet rules.</p>
        <button className="gw-primary">Issue team key</button>
      </fieldset>
      {secret && <div className="gw-secret">
        <label>Save this team key now. It disappears in one minute.
          <input autoFocus readOnly value={secret.token} onFocus={e => e.target.select()} autoComplete="off" />
        </label>
        <button type="button" onClick={() => setSecret(undefined)}>Hide key</button>
      </div>}
    </form>
    {error && <p role="alert">{error}</p>}
    {cards?.length === 0 && <p>No team keys issued or remaining.</p>}
    {cards?.map(card => <div className="gw-box gw-line" key={card.token_id}>
      <div><strong>{card.name}</strong> · <code>…{card.token_id.slice(-6)}</code>
        <p>{card.expires_at ? (card.expires_at * 1000 < Date.now() ? "Expired " : "Expires ") +
          new Date(card.expires_at * 1000).toLocaleString() : "No expiration"}
          {card.budget_daily != null && " · $" + card.budget_daily + " per day"}</p>
        {(["allow_providers", "deny_providers", "allow_models", "deny_models"] as const).map(key =>
          card[key] && <p key={key}>{key.replace("_", " ")} · {card[key]}</p>)}
      </div>
      <button disabled={busy} onClick={() => void update(undefined, card)}>Revoke</button>
    </div>)}
  </>;
}
