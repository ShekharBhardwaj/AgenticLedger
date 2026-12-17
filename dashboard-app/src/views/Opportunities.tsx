import { useEffect, useState } from "react";
import { get } from "../api";
import type { Revision } from "../datasets";
import ConfidenceSummary from "./Confidence";
import type { CandidateResult, Metrics } from "./ModelComparison";

type Opportunity = Pick<Revision, "dataset_id" | "name" | "version" | "project" | "original_count"> & {
  status: "trial" | "running" | "unavailable" | "review";
  reason?: string;
  original: Metrics | null;
  source_models: string[];
  candidates: (CandidateResult & { started_at: number })[];
  best_job_ids: string[];
  cases: number | null;
  savings_pct: number | null;
  savings_usd: number | null;
};

const currency = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", maximumFractionDigits: 8,
});
const usd = (value: number | null) => value == null ? "Unpriced" :
  value > 0 && value < 1e-8 ? "<$0.00000001" : currency.format(value);
const label = (c: CandidateResult) => c.model + " · " + c.provider;

function reduction(percent: number) {
  if (percent < 0.01) return "<0.01%";
  if (percent > 99.99 && percent < 100) return ">99.99%";
  return Number(percent.toFixed(2)) + "%";
}

function Estimate({ savings, cases }: { savings: number; cases: number }) {
  const [volume, setVolume] = useState("");
  const [share, setShare] = useState(10);
  const count = Number(volume);
  const valid = Number.isSafeInteger(count) && count > 0;
  return <details>
    <summary>Estimate monthly savings</summary>
    <div className="compare-row">
      <label>Comparable tasks per month
        <input type="number" min="1" placeholder="Enter monthly volume" value={volume}
          onChange={e => setVolume(e.target.value)} />
      </label>
      <label>Trial share · {share}%
        <input type="range" min="1" max="100" value={share} onChange={e => setShare(Number(e.target.value))} />
      </label>
    </div>
    <output>{valid ? usd(savings / cases * count * share / 100) + " estimated savings per month" :
      "Enter a positive whole number of tasks."}</output>
    <small>Average savings per attempted case × monthly volume × trial share. Assumes the same mix of
      requests and prices. Changing this estimate never routes traffic.</small>
  </details>;
}

function Measurement({ data, cases }: { data: Metrics; cases: number }) {
  return <div className="cost-measure">
    <span>{data.passed} / {cases} passed</span>
    <span>{usd(data.cost_usd)} total</span>
    <span>{data.passed ? usd(data.cost_per_pass_usd) + " per success" : "No successful tasks"}</span>
  </div>;
}

function OpportunityCard({ row }: { row: Opportunity }) {
  const link = "#/evaluations?id=" + row.dataset_id + "&version=" + row.version;
  const best = row.candidates.filter(c => row.best_job_ids.includes(c.job_id));
  const others = row.candidates.filter(c => !row.best_job_ids.includes(c.job_id));
  return <article className="dataset-card cost-card" aria-label={row.name}>
    <div className="compare-title">
      <h3><a href={link}>{row.name} · v{row.version}</a></h3>
      <small>{row.project || "Unfiled"}{row.cases != null &&
        " · " + row.cases + " of " + row.original_count + " cases verified and linked"}</small>
    </div>
    {row.savings_pct != null && row.savings_usd != null && row.cases ?
      <div className="cost-trial">
        <strong>{reduction(row.savings_pct)} lower cost</strong>
        <div>{best.length > 1 ? "Tied for trial" : "Consider a trial"} · {best.map(label).join(" or ")}
          <small>{usd(row.savings_usd)} saved on {row.cases} cases. Every check and configured threshold passed.</small>
        </div>
      </div> : <p>{row.reason}</p>}
    {row.savings_usd != null && row.cases && <Estimate savings={row.savings_usd} cases={row.cases} />}
    {row.original && row.cases && <div className="cost-model">
      <b>Original · {row.source_models.join(", ")}</b>
      <Measurement data={row.original} cases={row.cases} />
    </div>}
    {[...best, ...others].map(c => <div key={c.job_id} className="cost-model">
      <div className="compare-title">
        <b>{label(c)}
          {c.metrics?.savings_usd != null && c.metrics.savings_usd > 0 && !!row.original?.cost_usd &&
            " · " + reduction(100 * c.metrics.savings_usd / row.original.cost_usd) + " cheaper"}
        </b>
        <a href={link + "&job=" + encodeURIComponent(c.job_id)} aria-label={"Open report for " + label(c)}>Open report →</a>
      </div>
      {c.metrics && <Measurement data={c.metrics} cases={c.total} />}
      <small>{new Date(c.started_at * 1000).toLocaleString()} · {c.status === "running" ?
        "Replaying " + c.done + " / " + c.total : c.reason}</small>
      <ConfidenceSummary value={c.confidence} />
    </div>)}
    {!row.candidates.length && <a href={link}>Review dataset →</a>}
  </article>;
}

export default function Opportunities() {
  const [rows, setRows] = useState<Opportunity[]>();
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [query, setQuery] = useState("");
  const [trials, setTrials] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    // A user can switch to Savings as soon as dispatch starts. Catch short jobs
    // without continuously rescanning the ledger or adding unbounded audit rows.
    let timer: number | undefined;
    async function read(attempt: number) {
      try {
        const data = await get<{ datasets: Opportunity[] }>("/api/replay/opportunities", controller.signal);
        if (controller.signal.aborted) return;
        setRows(data.datasets);
        if (attempt < 3 && data.datasets.some(row => row.status === "running")) {
          timer = window.setTimeout(() => void read(attempt + 1), 3000 * 2 ** attempt);
        }
      } catch (e) {
        if (!controller.signal.aborted) setError(e instanceof Error ? e.message : "Could not load savings.");
      }
    }
    void read(0);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [reload]);

  const visible = rows?.filter(row => (!trials || row.status === "trial") &&
    [row.name, row.project || "Unfiled", ...row.source_models, ...row.candidates.map(label)]
      .join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  return <div className="main datasets"><div className="dataset-inner">
    <a href="#/evaluations">← All datasets</a>
    <div className="compare-title">
      <h2>Cost optimization</h2>
      <button className="link-btn" disabled={!rows && !error}
        onClick={() => { setRows(undefined); setError(""); setReload(n => n + 1); }}>Refresh</button>
    </div>
    <p>Find models that cost less and pass every check. Reviewing savings sends no model requests and leaves routing unchanged.</p>
    {error ? <p role="alert">{error}</p> : !rows ? <p role="status">Checking saved replays…</p> :
      rows.length === 0 ? <section className="dataset-card">
        <h3>Start with a task you repeat</h3>
        <p>Open a trace, add a call to a dataset, verify the right answer and replay it with another model.</p>
        <a href="#/traces">Browse traces →</a>
      </section> : <>
        <b>Datasets with a trial candidate · {rows.filter(r => r.status === "trial").length} of {rows.length}</b>
        <small>Ranked by sample savings using the latest visible replay per model and provider on each current version.</small>
        <details className="cost-method">
          <summary>How savings are calculated</summary>
          <p>Each task is one verified call. Cost per success divides the cost of all attempts by the number that passed.
            The lowest cost per success wins among candidates that pass every check and threshold at a lower total cost.
            Datasets can overlap, so keep their estimates separate. Validate on more cases before switching.</p>
        </details>
        <div className="cost-filters">
          <input type="search" aria-label="Find savings" placeholder="Dataset, project or model"
            value={query} onChange={e => setQuery(e.target.value)} />
          <label className="critical-choice"><input type="checkbox" checked={trials}
            onChange={e => setTrials(e.target.checked)} />Trial candidates only</label>
        </div>
        {visible?.map(row => <OpportunityCard key={row.dataset_id} row={row} />)}
        {!visible?.length && <p>No matching datasets. <button className="link-btn" onClick={() => {
          setQuery(""); setTrials(false);
        }}>Clear filters</button></p>}
      </>}
  </div></div>;
}
