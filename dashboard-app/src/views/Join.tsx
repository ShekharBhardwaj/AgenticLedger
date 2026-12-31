import { useEffect, useState } from "react";
import "./governance.css";

interface Offer {
  who: string | null; role: string; projects: string[] | null; again: boolean;
  accounts: { id: string; name: string }[];
}
const MAY: Record<string, string> = {
  viewer: "You can look at the work recorded here.",
  editor: "You can look at the work recorded here and organize it.",
  admin: "You can see everything here and change its settings.",
};

async function send<T>(path: string, link: string): Promise<T> {
  const answer = await fetch(path, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ link }),
  });
  const body = await answer.json().catch(() => ({}));
  if (!answer.ok) throw new Error(typeof body.detail === "string" ? body.detail : "The ledger did not answer. Try again in a moment.");
  return body as T;
}

/** What someone sees who opens an invite. They are nobody here yet, so nothing else is loaded. */
export default function Join({ link }: { link: string }) {
  const [offer, setOffer] = useState<Offer>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => { send<Offer>("/auth/join", link).then(setOffer).catch(e => setError(e.message)); }, [link]);
  async function act(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    try { await work(); }
    catch (e) { setError(e instanceof Error ? e.message : "That did not work. Try again."); setBusy(false); }
  }
  return <main className="join-page">
    <img src="/app/assets/raccoon.svg" width="48" height="48" alt="" />
    <h1>{offer?.again ? "Sign in again" : "Join this ledger"}</h1>
    {!offer && !error && <p>Checking your invite…</p>}
    {error && <p role="alert">{error}</p>}
    {offer && <>
      <p>{offer.who ? <>This invite is for <b>{offer.who}</b>. </> : null}{MAY[offer.role]}
        {offer.projects ? ` It covers ${offer.projects.join(", ")}.` : ""}</p>
      {offer.accounts.length > 0 ? offer.accounts.map(way =>
        <button key={way.id} className="link-btn" disabled={busy} onClick={() => act(async () => {
          location.assign((await send<{ url: string }>(`/auth/${way.id}/join`, link)).url);
        })}>Continue with {way.name}</button>) :
        <button className="link-btn" disabled={busy} onClick={() => act(async () => {
          await send("/auth/join/accept", link);
          location.replace("/app");
        })}>{offer.again ? "Sign in" : "Join"}{offer.who ? ` as ${offer.who}` : ""}</button>}
      {offer.accounts.length === 0 && <p className="muted">This signs in this browser only, and the link then stops working. For another device, ask for another link.</p>}
    </>}
  </main>;
}
