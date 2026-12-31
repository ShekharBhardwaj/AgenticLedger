import { useEffect, useState } from "react";
import { apiKey, authStatus, AuthStatus, del, get, post, whoami, WhoAmI } from "../api";

interface MyKey {
  token_id: string; name: string; role: string; created_at: number;
  expires_at: number | null; revoked_at: number | null; personal: boolean; program?: string | null;
}
interface Invite {
  id: string; who: string | null; role: string; projects: string[] | null; expires_at: number;
  state: "open" | "used" | "expired" | "ended"; link?: string;
}
interface NewKey { token: string; token_id: string; name: string; expires_at: number }
interface Person {
  id: string; email: string | null; name: string | null; role: string; last_login_at: string;
  joined_by?: "link" | "google" | "github" | null; projects?: string[] | null;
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
      <span>{key.name} · {key.program ? `${key.program}, connected by signing in` : key.personal ? "made by you" : "given to you by an administrator"} · {key.expires_at ? `works until ${day(key.expires_at)}` : "does not run out"}</span>
      <button className="link-btn" disabled={busy} onClick={() => end(key)} aria-label={`End key ${key.name}`}>End key</button>
    </div>)}
    {who.personal_keys && <form className="governance-actions" onSubmit={e => {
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
    </form>}
  </div>;
}

const listed = (text: string) => { const names = text.split(",").map(p => p.trim()).filter(Boolean); return names.length ? names : undefined; };

/** Shown once: whoever holds it can come in. */
function OneLink({ made, onHide }: { made: Invite; onHide: () => void }) {
  return <div className="new-key">
    <label>Send this link to {made.who ?? "one person"} only. It is shown once and works once, until {day(made.expires_at)}.
      <input readOnly value={made.link} onFocus={e => e.target.select()} /></label>
    <button className="link-btn" onClick={onHide}>I have copied it, hide the link</button>
  </div>;
}

function Access({ role, setRole, projects, setProjects }: {
  role: string; setRole: (v: string) => void; projects: string; setProjects: (v: string) => void;
}) {
  return <>
    <label>They can{" "}
      <select value={role} onChange={e => setRole(e.target.value)}>
        <option value="viewer">look (viewer)</option>
        <option value="editor">look and organize (editor)</option>
        <option value="admin">change everything (admin)</option>
      </select></label>
    <label>Only these projects, separated by commas. Empty means no limit.
      <input value={projects} onChange={e => setProjects(e.target.value)} /></label>
  </>;
}

/** For an administrator where no company sign-in decides who comes in. */
function Invites({ accounts }: { accounts: string[] }) {
  const [invites, setInvites] = useState<Invite[]>();
  const [who, setWho] = useState("");
  const [role, setRole] = useState("viewer");
  const [projects, setProjects] = useState("");
  const [made, setMade] = useState<Invite>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const load = () => get<Invite[]>("/api/invites").then(setInvites);
  useEffect(() => { load().catch(e => setError(said(e, "Unable to list invites."))); }, []);
  async function act(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try { await work(); await load(); }
    catch (e) { setError(said(e, "Unable to update invites.")); }
    finally { setBusy(false); }
  }
  return <div className="approval-review" role="group" aria-label="Invites">
    <b>Invite someone</b>
    <div className="muted">{accounts.length ? `They sign in with ${accounts.join(" or ")}, and the invite decides what they may do.`
      : "They sign in with the link alone. Their work is recorded under the name you give here."}</div>
    {error && <p role="alert">{error}</p>}
    {made && <OneLink made={made} onHide={() => setMade(undefined)} />}
    {invites?.filter(i => i.state === "open").map(i => <div key={i.id} className="agent-session">
      <span>{i.who ?? "Anyone with the link"} · {i.role} · waiting, until {day(i.expires_at)}</span>
      <button className="link-btn" disabled={busy} aria-label={`End invite for ${i.who ?? "anyone"}`}
              onClick={() => act(async () => { await del("/api/invites/" + i.id); setMade(m => m?.id === i.id ? undefined : m); })}>End invite</button>
    </div>)}
    <form className="governance-actions" onSubmit={e => {
      e.preventDefault();
      void act(async () => {
        setMade(await post<Invite>("/api/invites", { role, who: who.trim() || undefined, projects: listed(projects) }));
        setWho("");
      });
    }}>
      <label>{accounts.length ? "Their email address there. Empty means anyone with the link." : "Their name"}
        <input value={who} maxLength={200} onChange={e => setWho(e.target.value)} /></label>
      <Access {...{ role, setRole, projects, setProjects }} />
      <button className="link-btn" disabled={busy || (!accounts.length && !who.trim())}>Make an invite link</button>
    </form>
  </div>;
}

/** Everyone who has signed in, for an administrator: who has access, and taking it away. */
function Everyone({ me }: { me?: string | null }) {
  const [people, setPeople] = useState<Person[]>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState("");
  const [made, setMade] = useState<Invite>();
  const [changing, setChanging] = useState<string>();
  const [role, setRole] = useState("viewer");
  const [projects, setProjects] = useState("");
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
    {made && <OneLink made={made} onHide={() => setMade(undefined)} />}
    {people?.length === 0 && <p>Nobody has signed in yet.</p>}
    {people?.map(p => <div key={p.id} className="agent-session">
      <span>{label(p)} · {p.role}{p.projects ? ` in ${p.projects.join(", ") || "no project"}` : ""} · {p.removed_at ? `removed ${day(p.removed_at)}`
        : `${count(p.active_signins, "sign-in")} · ${count(p.active_keys, "key")} · last signed in ${day(p.last_login_at)}`}</span>
      {p.removed_at ? <button className="link-btn" disabled={busy} onClick={() => restore(p)} aria-label={`Let ${label(p)} back in`}>Let back in</button>
        : p.id === me ? <span className="muted">you</span>
        : <>
          {p.joined_by && <button className="link-btn" disabled={busy} aria-label={`Change access of ${label(p)}`} onClick={() => {
            setChanging(changing === p.id ? undefined : p.id); setRole(p.role); setProjects((p.projects ?? []).join(", "));
          }}>Change access</button>}
          {p.joined_by === "link" && <button className="link-btn" disabled={busy} aria-label={`New sign-in link for ${label(p)}`} onClick={() => act(async () => {
            setMade(await post<Invite>(`/api/people/${p.id}/link`, {}));
            return `A new sign-in link for ${label(p)} is ready.`;
          })}>New sign-in link</button>}
          <button className="link-btn" disabled={busy} onClick={() => remove(p)} aria-label={`Remove ${label(p)}`}>Remove</button>
        </>}
      {changing === p.id && <form className="governance-actions" onSubmit={e => {
        e.preventDefault();
        void act(async () => {
          await post(`/api/people/${p.id}/access`, { role, projects: listed(projects) });
          setChanging(undefined);
          return `${label(p)} is now ${role}.`;
        });
      }}>
        <Access {...{ role, setRole, projects, setProjects }} />
        <button className="link-btn" disabled={busy}>Save access</button>
      </form>}
    </div>)}
  </div>;
}

export default function PeoplePanel() {
  const [who, setWho] = useState<WhoAmI>();
  const [signIn, setSignIn] = useState<boolean>();
  const [status, setStatus] = useState<AuthStatus>();
  const [error, setError] = useState("");
  useEffect(() => {
    whoami(apiKey).then(setWho).catch(e => setError(said(e, "Unable to check who you are.")));
    authStatus().then(s => { setSignIn(s.people ?? s.enabled); setStatus(s); }).catch(() => setSignIn(false));
  }, []);
  const person = who?.source === "sso";
  return <section className="governance people-panel" aria-label="People and keys">
    {error && <p role="alert">{error}</p>}
    {signIn === false && <p className="muted">Signing in is not set up on this ledger, so there are no people to list. Set <code>AGENTICLEDGER_API_KEY</code> to invite people here, or <code>AGENTICLEDGER_OIDC_ISSUER</code> to use a company sign-in.</p>}
    {who?.own_only && <p>You see the work done with your own keys{who.projects?.length ? `, and everything filed under ${who.projects.join(", ")}` : ""}. Other members cannot see yours unless it is filed under a project of theirs. Administrators see everything.</p>}
    {who && person && <MyKeys who={who} />}
    {who && person && !who.personal_keys && (
      <p className="muted">Making your own keys is off. An administrator can turn it on with <code>AGENTICLEDGER_PERSONAL_KEYS=on</code>.</p>)}
    {who && signIn && !person && <p className="muted">You opened this dashboard with a key. Sign in as yourself to make keys that carry your name.</p>}
    {who && status?.invites && who.role === "admin" && !who.projects && <Invites accounts={(status.accounts ?? []).map(a => a.name)} />}
    {who && signIn && who.role === "admin" && !who.projects && <Everyone me={who.person_id} />}
  </section>;
}
