import { useEffect, useState } from "react";
import { apiKey, authStatus, del, get, post, whoami, WhoAmI } from "../api";

interface MyKey {
  token_id: string; name: string; role: string; created_at: number;
  expires_at: number | null; revoked_at: number | null; personal: boolean;
}
interface NewKey { token: string; token_id: string; name: string; expires_at: number }
interface Person {
  id: string; email: string | null; name: string | null; role: string; last_login_at: string;
  removed_at: string | null; active_signins: number; active_keys: number;
}

// Keys carry seconds, people carry written times.
const day = (at: number | string) => new Date(typeof at === "number" ? at * 1000 : at).toLocaleDateString();
const said = (e: unknown, otherwise: string) => e instanceof Error ? e.message : otherwise;
const count = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** What to paste so a coding agent sends its calls here with this key. */
function setups(token: string) {
  return [
    ["Claude Code, in the terminal that starts it",
      `export ANTHROPIC_BASE_URL="${location.origin}"\nexport ANTHROPIC_CUSTOM_HEADERS="x-agenticledger-ingest-key: ${token}"`],
    ["Codex, in ~/.codex/config.toml (it uses the OPENAI_API_KEY you have set)",
      `model_provider = "ledger"\n\n[model_providers.ledger]\nname = "Ledger"\nbase_url = "${location.origin}/v1"\nenv_key = "OPENAI_API_KEY"\nwire_api = "responses"\nhttp_headers = { "x-agenticledger-ingest-key" = "${token}" }`],
  ] as const;
}

/** Your own keys: each call made with one is recorded under your name. */
function MyKeys({ who }: { who: WhoAmI }) {
  const [keys, setKeys] = useState<MyKey[]>();
  const [name, setName] = useState("");
  const [days, setDays] = useState(30);
  const [made, setMade] = useState<NewKey>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const load = () => get<MyKey[]>("/api/me/keys").then(setKeys);
  useEffect(() => { load().catch(e => setError(said(e, "Unable to list your keys."))); }, []);
  async function act(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try { await work(); await load(); }
    catch (e) { setError(said(e, "Unable to update your keys.")); }
    finally { setBusy(false); }
  }
  const end = (key: MyKey) => {
    if (!window.confirm(`End the key "${key.name}"? Whatever uses it is refused from its next call.`)) return;
    return act(async () => {
      await del("/api/me/keys/" + key.token_id);
      setMade(current => current?.token_id === key.token_id ? undefined : current);
    });
  };
  const live = keys?.filter(k => !k.revoked_at && (!k.expires_at || k.expires_at * 1000 > Date.now()));
  return <div className="approval-review" role="group" aria-label="My keys">
    <b>My keys</b>
    <div className="muted">A key connects your agents to this ledger and records each call under {who.name ?? "your name"}. It cannot read anything here.</div>
    {error && <p role="alert">{error}</p>}
    {made && <div className="new-key">
      <label>Copy this key now. It is shown only once.
        <input readOnly value={made.token} onFocus={e => e.target.select()} /></label>
      {setups(made.token).map(([title, text]) => <details key={title}>
        <summary>{title}</summary><pre className="activity-pre">{text}</pre>
      </details>)}
      <button className="link-btn" onClick={() => setMade(undefined)}>I have copied it, hide the key</button>
    </div>}
    {live?.length === 0 && <p>You have no key yet.</p>}
    {live?.map(key => <div key={key.token_id} className="agent-session">
      <span>{key.name} · {key.personal ? "made by you" : "given to you by an administrator"} · {key.expires_at ? `works until ${day(key.expires_at)}` : "does not run out"}</span>
      <button className="link-btn" disabled={busy} onClick={() => end(key)} aria-label={`End key ${key.name}`}>End key</button>
    </div>)}
    <form className="governance-actions" onSubmit={e => {
      e.preventDefault();
      void act(async () => {
        setMade(await post<NewKey>("/api/me/keys", { name: name.trim(), days }));
        setName("");
      });
    }}>
      <label>Name, such as the computer it is for
        <input value={name} maxLength={80} onChange={e => setName(e.target.value)} /></label>
      <label>Works for{" "}
        <select value={days} onChange={e => setDays(Number(e.target.value))}>
          {[1, 7, 30, 90].map(n => <option key={n} value={n}>{count(n, "day")}</option>)}
        </select></label>
      <button className="link-btn" disabled={busy || !name.trim()}>Make a key</button>
    </form>
  </div>;
}

/** Everyone who has signed in, for an administrator: who has access, and taking it away. */
function Everyone({ me }: { me?: string | null }) {
  const [people, setPeople] = useState<Person[]>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState("");
  const load = () => get<Person[]>("/api/people").then(setPeople);
  useEffect(() => { load().catch(e => setError(said(e, "Unable to list people."))); }, []);
  async function act(work: () => Promise<string>) {
    setBusy(true);
    setError("");
    setDone("");
    try { setDone(await work()); await load(); }
    catch (e) { setError(said(e, "Unable to update this person.")); }
    finally { setBusy(false); }
  }
  const label = (p: Person) => p.email ?? p.name ?? p.id;
  const remove = (p: Person) => {
    if (!window.confirm(`Remove ${label(p)}? Every sign-in and every key of theirs ends now, and they cannot sign in again until you let them back in. Their records stay.`)) return;
    return act(async () => {
      const r = await post<{ signins_ended: number; keys_ended: number }>(`/api/people/${p.id}/remove`, {});
      return `${label(p)} is removed. ${count(r.signins_ended, "sign-in")} and ${count(r.keys_ended, "key")} ended.`;
    });
  };
  const restore = (p: Person) => act(async () => {
    await post(`/api/people/${p.id}/restore`, {});
    return `${label(p)} can sign in again. Their old keys stay ended.`;
  });
  return <div className="approval-review" role="group" aria-label="Everyone">
    <b>Everyone who has signed in</b>
    {error && <p role="alert">{error}</p>}
    {done && <p role="status">{done}</p>}
    {people?.length === 0 && <p>Nobody has signed in yet.</p>}
    {people?.map(p => <div key={p.id} className="agent-session">
      <span>{label(p)} · {p.role} · {p.removed_at ? `removed ${day(p.removed_at)}`
        : `${count(p.active_signins, "sign-in")} · ${count(p.active_keys, "key")} · last signed in ${day(p.last_login_at)}`}</span>
      {p.removed_at ? <button className="link-btn" disabled={busy} onClick={() => restore(p)} aria-label={`Let ${label(p)} back in`}>Let back in</button>
        : p.id === me ? <span className="muted">you</span>
        : <button className="link-btn" disabled={busy} onClick={() => remove(p)} aria-label={`Remove ${label(p)}`}>Remove</button>}
    </div>)}
  </div>;
}

export default function PeoplePanel() {
  const [who, setWho] = useState<WhoAmI>();
  const [signIn, setSignIn] = useState<boolean>();
  const [error, setError] = useState("");
  useEffect(() => {
    whoami(apiKey).then(setWho).catch(e => setError(said(e, "Unable to check who you are.")));
    authStatus().then(s => setSignIn(s.enabled)).catch(() => setSignIn(false));
  }, []);
  const person = who?.source === "sso";
  return <section className="governance people-panel" aria-label="People and keys">
    {error && <p role="alert">{error}</p>}
    {signIn === false && <p className="muted">Signing in is not set up on this ledger, so there are no people to list. It starts with <code>AGENTICLEDGER_OIDC_ISSUER</code>, under Configuration.</p>}
    {who?.own_only && <p>You see the work done with your own keys{who.projects?.length ? `, and everything filed under ${who.projects.join(", ")}` : ""}. Other members cannot see yours unless it is filed under a project of theirs. Administrators see everything.</p>}
    {who && person && (who.personal_keys ? <MyKeys who={who} /> :
      <p className="muted">Making your own keys is off. An administrator can turn it on with <code>AGENTICLEDGER_PERSONAL_KEYS=on</code>.</p>)}
    {who && signIn && !person && <p className="muted">You opened this dashboard with a key. Sign in as yourself to make keys that carry your name.</p>}
    {who && signIn && who.role === "admin" && !who.projects && <Everyone me={who.person_id} />}
  </section>;
}
