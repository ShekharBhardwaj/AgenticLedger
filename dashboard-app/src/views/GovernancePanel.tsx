import { useEffect, useState } from "react";
import { get, post } from "../api";
import "./governance.css";

const endpoint = "/api/governance";
interface Approval {
  id: string; expires: number; status: "pending" | "approved" | "rejected" | "used";
  reviewer: string | null; reason: string | null;
  summary: { model: string; provider: string; rules: string[]; targets: string[];
    agent_name: string | null; environment: string | null; team: string | null; tools: boolean; estimate_usd: number | null };
}
interface Overview {
  shared_budgets: boolean;
  daily: { cap: number; held: number; spent: number } | null;
  rules: { name: string; effect: "deny" | "approve"; [key: string]: string | boolean | number }[];
  approvals: Approval[];
}
interface Report {
  total: number; since: number; until: number;
  rows: { action: string; actor_role: string | null; events: number }[];
}

const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 8 });
const date = (seconds: number) => new Date(seconds * 1000).toLocaleString();

function AuditReport() {
  const [days, setDays] = useState(7);
  const [report, setReport] = useState<Report>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function generate() {
    setError("");
    setBusy(true);
    setReport(undefined);
    try { setReport(await get<Report>(endpoint + "/report?days=" + days)); }
    catch (e) { setError(e instanceof Error ? e.message : "Unable to read the audit log."); }
    finally { setBusy(false); }
  }
  function download() {
    const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "agenticledger-audit-" + days + "d.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return <details>
    <summary>Audit report</summary>
    <p className="muted">Count events by action and role across the fleet. The Audit trail below lists individual events and verifies the chain.</p>
    <div className="governance-actions">
      <select aria-label="Audit period" disabled={busy} value={days} onChange={e => {
        setDays(Number(e.target.value)); setReport(undefined);
      }}>
        {[1, 7, 30, 90].map(n => <option key={n} value={n}>{n === 1 ? "Last 24 hours" : "Last " + n + " days"}</option>)}
      </select>
      <button className="link-btn" disabled={busy} onClick={generate}>Generate report</button>
      {report && <button className="link-btn" onClick={download}>Download JSON</button>}
    </div>
    {error && <p role="alert">{error}</p>}
    {report && <>
      <p>{report.total} events · {date(report.since)} – {date(report.until)}</p>
      <table className="rtable">
        <thead><tr><th>Action</th><th>Role</th><th>Events</th></tr></thead>
        <tbody>{report.rows.map(row => <tr key={JSON.stringify([row.action, row.actor_role])}>
          <td>{row.action}</td><td>{row.actor_role || "Unassigned"}</td><td>{row.events}</td>
        </tr>)}</tbody>
      </table>
    </>}
  </details>;
}

function Review({ item, refresh }: { item: Approval; refresh: () => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const s = item.summary;
  async function decide(decision: "approved" | "rejected") {
    setBusy(true);
    setError("");
    try {
      await post(endpoint + "/approvals/" + item.id, { decision, reason: reason.trim() });
      refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to record this decision.");
      setBusy(false);
    }
  }
  return <article className="approval-review">
    <b>{s.rules.join(" · ")}</b>
    <div>{s.agent_name || "Unnamed agent"} · {s.environment || "Unknown environment"} · {s.team || "No team card"}</div>
    <div>{s.provider} · {s.model} · {s.tools ? "Tools supplied" : "No tools"}</div>
    <div>Possible models · {s.targets.join(", ")} · {s.estimate_usd == null ? "Unpriced" : money.format(s.estimate_usd) + " estimated"}</div>
    <p className="muted">Request {item.id} · Expires {date(item.expires)}</p>
    <label>Decision reason
      <input value={reason} maxLength={300} disabled={busy} placeholder="Give a short reason without sensitive details"
        onChange={e => setReason(e.target.value)} />
    </label>
    <div className="governance-actions">
      <button className="compare-primary" disabled={busy || !reason.trim()} onClick={() => decide("approved")}>Approve once</button>
      <button className="link-btn" disabled={busy || !reason.trim()} onClick={() => decide("rejected")}>Reject</button>
    </div>
    {error && <p role="alert">{error}</p>}
  </article>;
}

export default function GovernancePanel() {
  const [overview, setOverview] = useState<Overview>();
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const refresh = () => { setOverview(undefined); setRevision(n => n + 1); };
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    get<Overview>(endpoint, controller.signal)
      .then(data => { if (!controller.signal.aborted) setOverview(data); })
      .catch(e => { if (!controller.signal.aborted) setError(e.message); });
    return () => controller.abort();
  }, [revision]);
  const pending = overview?.approvals.filter(item => item.status === "pending") ?? [];
  const decided = overview?.approvals.filter(item => item.status !== "pending") ?? [];
  const daily = overview?.daily;
  return <section aria-label="Enterprise governance" className="governance">
    <div className="section-title">Enterprise governance</div>
    <div className="governance-actions">
      {overview && <b>{overview.shared_budgets ? "Shared budgets" : "Local budgets"} · {pending.length} awaiting review</b>}
      <button className="link-btn" onClick={refresh}>Refresh governance</button>
    </div>
    {error && <p role="alert">{error}</p>}
    {daily && <div className="shared-spend">
      <div>Today in UTC · {money.format(daily.spent)} spent · {money.format(daily.held)} reserved · {money.format(daily.cap)} limit</div>
      <progress aria-label="Daily spend including reservations" max={daily.cap || 1} value={daily.spent + daily.held} />
    </div>}
    {overview && <>
      {pending.length > 0 && <p>Approval allows one matching retry before expiry. The caller must resubmit the request.
        Other policies and budgets still apply.</p>}
      {pending.map(item => <Review key={item.id} item={item} refresh={refresh} />)}
      {decided.length > 0 && <details>
        <summary>Recent decisions · {decided.length}</summary>
        {decided.map(item => <p key={item.id}><b>{item.status} · {item.summary.model}</b> · {item.reviewer} · {item.reason}
          <br /><span className="muted">{item.id}</span></p>)}
      </details>}
      <details>
        <summary>Active policies · {overview.rules.length}</summary>
        {!overview.rules.length && <p>Configure rules in the governance section of the ledger configuration file and restart.</p>}
        {overview.rules.map(({ name, effect, ...filters }) => <p key={name}>
          <b>{name} · {effect === "deny" ? "Deny" : "Require approval"}</b><br />
          {Object.entries(filters).map(([key, value]) => key.replace(/_/g, " ") + " = " + value).join(" · ") || "All calls"}
        </p>)}
      </details>
      <AuditReport />
    </>}
  </section>;
}
