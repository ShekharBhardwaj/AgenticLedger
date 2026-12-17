import { useEffect, useState } from "react";
import { get } from "../api";
import "./governance.css";

interface Overview {
  storage: string; deployment: string; stopped: boolean;
  checks: Record<string, boolean>; months: string[];
  current?: {
    account: string; plan: string; requests: number; included: number; month: string;
    base_cents: number; per_thousand_cents: number; total_cents: number; overage_cents: number;
  };
}

const checks = [
  ["dashboard", "Dashboard sign-in", "Set a dashboard API key or configure single sign-on."],
  ["ingest", "Proxy authentication", "Set AGENTICLEDGER_INGEST_KEY and supply it on model requests."],
  ["audit", "Audit trail", "Enable audit logging."],
  ["keyed_audit", "Signed audit chain", "Configure AGENTICLEDGER_AUDIT_HMAC_KEY before starting a new ledger."],
  ["shared_budgets", "Shared budgets", "Configure a shared budget in the governance policy."],
  ["first_capture", "First successful capture", "Send a model request through the proxy and refresh Settings."],
];
const dollars = (cents: number) => (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });

export default function PlatformPanel() {
  const [data, setData] = useState<Overview>();
  const [month, setMonth] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    get<Overview>("/api/platform", controller.signal).then(report => {
      setData(report);
      setMonth(report.current?.month ?? "");
    }).catch(e => { if (!controller.signal.aborted) setError(e.message); });
    return () => controller.abort();
  }, []);

  async function download() {
    setBusy(true);
    setError("");
    try {
      const report = await get("/api/platform/statements/" + month);
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }));
      a.download = "usage-" + month + ".json";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Download failed.");
    } finally { setBusy(false); }
  }

  const usage = data?.current;
  const done = checks.filter(([key]) => data?.checks[key]).length;
  return <section className="governance" aria-label="Deployment and usage">
    <div className="section-title">Deployment and usage</div>
    {error && <p role="alert">{error}</p>}
    {data && <div className="approval-review">
      <b>{usage?.account ?? "Ledger"}</b> · {data.deployment} · {data.storage}
      {data.stopped && <p role="alert">Operator stop is active.</p>}
      <details>
        <summary>Setup checklist · {done} of {checks.length} complete</summary>
        <ul>{checks.map(([key, title, hint]) =>
          <li key={key}><b>{title}</b> · {data.checks[key] ? "Complete" : hint}</li>)}</ul>
      </details>
      {usage ? <>
        <p><b>{dollars(usage.total_cents)} estimated</b> · {usage.plan} · {usage.month} UTC</p>
        <div>{usage.requests.toLocaleString()} successful requests · {usage.included.toLocaleString()} included</div>
        <div>{dollars(usage.base_cents)} base + {dollars(usage.overage_cents)} usage at {dollars(usage.per_thousand_cents)} per 1,000 extra requests</div>
        <div className="governance-actions">
          <label>Statement month <select value={month} disabled={busy} onChange={e => setMonth(e.target.value)}>
            {data.months.map(m => <option key={m}>{m}</option>)}
          </select></label>
          <button className="link-btn" disabled={busy || !month} onClick={download}>Download signed statement</button>
        </div>
        <div className="muted">The current month is provisional. No payment is collected.</div>
      </> : <div className="muted">Usage billing is off.</div>}
    </div>}
  </section>;
}
