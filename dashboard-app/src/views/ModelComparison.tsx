import { useEffect, useState } from "react";
import { fmtUsd, JobSummary, post } from "../api";

import ConfidenceSummary, { Confidence } from "./Confidence";

export interface Metrics {
  passed: number;
  cost_usd: number | null;
  quality: number;
  tool_accuracy: number | null;
  cost_per_pass_usd: number | null;
  p95_latency_ms: number | null;
}

export interface CandidateResult {
  confidence?: Confidence | null;
  job_id: string;
  model: string;
  provider: string;
  status: "running" | "waiting" | "done";
  done: number;
  total: number;
  completed?: number;
  cancel_requested: boolean;
  reason?: string;
  metrics: null | (Metrics & {
    recommendation: "trial" | "keep" | "insufficient" | "review";
    thresholds: "pass" | "fail" | "not_configured" | "insufficient";
    savings_usd: number | null;
    regressions: number;
    improvements: number;
  });
}

interface Results {
  status: "running" | "done";
  original: Metrics | null;
  candidates: CandidateResult[];
  best_job_ids: string[];
}

const outcomes = { trial: "Trial eligible", keep: "Keep original", insufficient: "Insufficient evidence", review: "Review both" };
const limits = { pass: "Met", fail: "Missed", not_configured: "None set", insufficient: "Insufficient data" };
const percent = (value: number | null) => value == null ? "—" : Number((100 * value).toFixed(1)) + "%";
const identity = (job: JobSummary) => JSON.stringify([job.provider, job.model]);

function Measures({ data, total }: { data: Metrics; total: number }) {
  return <>
    <td>{data.passed} / {total}</td>
    <td>{percent(data.quality)}</td>
    <td>{percent(data.tool_accuracy)}</td>
    <td>{fmtUsd(data.cost_usd)}</td>
    <td>{data.passed ? fmtUsd(data.cost_per_pass_usd) : "No passes"}</td>
    <td>{data.p95_latency_ms == null ? "—" : Math.round(data.p95_latency_ms) + " ms"}</td>
  </>;
}

export default function ModelComparison({ history, initial, datasetId, version, canEdit, select }: {
  history: JobSummary[]; initial: JobSummary[]; datasetId: string; version: number;
  canEdit?: boolean; select: (id: string) => void;
}) {
  const [jobs, setJobs] = useState(initial);
  const [results, setResults] = useState<Results>();
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [stopping, setStopping] = useState<string[]>([]);

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    if (jobs.length < 2) return;
    const read = async () => {
      try {
        const data = await post<Results>("/api/replay/compare/results", {
          dataset_id: datasetId, version, job_ids: jobs.map(j => j.job_id),
        });
        if (!active) return;
        setResults(data);
        if (data.status === "running") timer = window.setTimeout(read, 1200);
      } catch (e) {
        if (active) {
          setResults(undefined);
          setError(e instanceof Error ? e.message : "Could not load the comparison.");
        }
      }
    };
    void read();
    return () => { active = false; window.clearTimeout(timer); };
  }, [jobs, datasetId, version, reload]);

  const cancel = async (id: string) => {
    setStopping(ids => [...ids, id]);
    try {
      await post("/api/replay/jobs/" + encodeURIComponent(id) + "/cancel", {});
    } catch (e) {
      setStopping(ids => ids.filter(value => value !== id));
      setError(e instanceof Error ? e.message : "Could not cancel this model.");
    }
  };

  const best = results?.candidates.filter(c => results.best_job_ids.includes(c.job_id)) ?? [];
  const running = results?.status === "running";
  return <section aria-label="Model comparison results">
    <h3>Model comparison · v{version}</h3>
    <p>Same verified cases and thresholds. Viewing saved results never sends requests to models.</p>
    <details>
      <summary>Choose saved replays ({jobs.length} selected)</summary>
      <p>Select two to four different models or destinations. Uncheck a replay to replace it.</p>
      {history.map((h, i) => {
        const checked = jobs.some(j => j.job_id === h.job_id);
        return <label className="saved-choice" key={h.job_id}>
          <input type="checkbox" checked={checked}
            disabled={!checked && (jobs.length >= 4 || jobs.some(j => identity(j) === identity(h)))}
            onChange={() => {
              setResults(undefined);
              setError("");
              setJobs(checked ? jobs.filter(j => j.job_id !== h.job_id) : [...jobs, h]);
            }} />
          {h.model} · {h.provider} · Replay {i + 1}
        </label>;
      })}
    </details>
    {error && <p role="alert" className="replay-error">{error}{" "}
      <button className="link-btn" onClick={() => { setError(""); setReload(n => n + 1); }}>Refresh results</button>
    </p>}
    {jobs.length < 2 ? <p>Select at least two saved replays.</p> : !results && !error &&
      <p role="status">Loading results…</p>}
    {results && <>
      <div className="compare-confirm" role="status">
        <strong>{running ? "Comparing models…" : best.length === 0 ? "No candidate qualifies for a trial" :
          (best.length > 1 ? "Tied for lowest cost per pass · " : "Best trial candidate · ") +
          best.map(c => c.model + " (" + c.provider + ")").join(", ")}</strong>
        <div>Lowest cost per passed case among models that pass every check, meet any thresholds and
          cost less than the original. No routing changes.</div>
      </div>
      <div className="comparison-scroll" tabIndex={0} role="region" aria-label="Comparison metrics">
        <table className="grid">
          <thead><tr><th>Model</th><th>Passed</th><th>Quality</th><th>Tools</th><th>Cost</th>
            <th>Cost / pass</th><th>P95 latency</th><th>Savings</th><th>Thresholds</th></tr></thead>
          <tbody>
            {results.original && <tr><th scope="row">Original</th>
              <Measures data={results.original} total={results.candidates[0].total} /><td>—</td><td>—</td>
            </tr>}
            {results.candidates.map(c => <tr key={c.job_id}>
              <th scope="row">{c.model}<small>{c.provider}</small></th>
              {c.metrics ? <>
                <Measures data={c.metrics} total={c.total} />
                <td>{c.metrics.savings_usd == null || !results.original?.cost_usd ? "—" :
                  percent(c.metrics.savings_usd / results.original.cost_usd)}</td>
                <td>{limits[c.metrics.thresholds]}</td>
              </> : <td colSpan={8}>{c.status === "waiting" ? "Ready for grading" : c.status === "running"
                ? "Replaying " + c.done + " / " + c.total
                : "Incomplete · " + c.completed + " / " + c.total + " replayed"}</td>}
            </tr>)}
          </tbody>
        </table>
      </div>
      <small>Quality is the share of checks passed. A dash means the measure is unavailable or does not apply.</small>
      {results.candidates.map(c => <div className="compare-step" key={c.job_id}>
        <div className="compare-title">
          <strong>{c.model} · {c.provider}</strong>
          {c.status === "running" ? canEdit && <button className="link-btn"
            disabled={c.cancel_requested || stopping.includes(c.job_id)} onClick={() => cancel(c.job_id)}>
            {c.cancel_requested || stopping.includes(c.job_id) ? "Stopping…" : "Cancel remaining cases"}
          </button> : <button className="link-btn" onClick={() => select(c.job_id)}>Open report</button>}
        </div>
        {c.metrics && <b className={c.metrics.recommendation === "trial" ? "compare-save" : "compare-alert"}>
          {outcomes[c.metrics.recommendation]} · {c.metrics.regressions} newly failing · {c.metrics.improvements} newly passing
        </b>}
        {c.reason && <div>{c.reason}</div>}
        <ConfidenceSummary value={c.confidence} />
      </div>)}
    </>}
  </section>;
}
