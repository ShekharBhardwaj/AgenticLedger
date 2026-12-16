import { useState } from "react";
import { fmtUsd, JobSummary, post } from "../api";
import { ThresholdReport, ThresholdResults } from "./Thresholds";

import ConfidenceSummary, { Confidence } from "./Confidence";

interface Measures {
  passed: number;
  success_rate: number;
  quality: number;
  tool_accuracy: number | null;
  p95_latency_ms: number | null;
  cost_usd: number | null;
  cost_per_pass_usd: number | null;
}

interface Report {
  confidence?: Confidence | null;
  status: "pass" | "block";
  previous: Measures;
  current: Measures;
  evaluated: number;
  excluded: number;
  critical_failures: number;
  regressions: number;
  improvements: number;
  reasons: string[];
  thresholds: ThresholdReport;
  failures: { case: number; critical: boolean; failed: string[]; newly_failed: string[]; incomplete: boolean }[];
}

const percent = (n: number | null) => n == null ? "—" : Number((n * 100).toFixed(2)) + "%";
const measures: [string, (m: Measures) => string][] = [
  ["Task success", m => percent(m.success_rate)],
  ["Checks passed", m => percent(m.quality)],
  ["Tool accuracy", m => percent(m.tool_accuracy)],
  ["Total cost", m => fmtUsd(m.cost_usd)],
  ["Cost per pass", m => m.passed ? fmtUsd(m.cost_per_pass_usd) : "No passes"],
  ["P95 latency", m => m.p95_latency_ms == null ? "—" : Math.round(m.p95_latency_ms) + " ms"],
];

export default function RegressionCheck({ history, datasetId, version, selected }: {
  history: JobSummary[]; datasetId: string; version: number; selected: string;
}) {
  const [baseline, setBaseline] = useState("");
  const [candidate, setCandidate] = useState(history.find(j => j.job_id === selected)?.job_id ??
    history[history.length - 1].job_id);
  const [report, setReport] = useState<Report>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  function clear() {
    setReport(undefined);
    setError("");
  }

  async function check() {
    clear();
    setBusy(true);
    try {
      setReport(await post<Report>("/api/replay/regression", {
        dataset_id: datasetId, version, candidate_job_id: candidate, baseline_job_id: baseline || undefined,
      }));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not verify release readiness.");
    } finally {
      setBusy(false);
    }
  }

  const pin = "agenticledger regression --dataset " + datasetId + " --version " + version;
  const options = history.map((j, i) => <option key={j.job_id} value={j.job_id}>
    {j.model} · {j.provider} · Replay {i + 1}
  </option>);
  return <details className="release-check">
    <summary>Check for regressions</summary>
    <p>Compare two results on version {version} without calling a model. New failures, critical failures
      and missed limits block release. By default every case must pass.</p>
    <fieldset className="compare-row" disabled={busy}>
      <label>Previous result
        <select value={baseline} onChange={e => { clear(); setBaseline(e.target.value); }}>
          <option value="">Original recorded calls</option>{options}
        </select>
      </label>
      <label>Release candidate
        <select value={candidate} onChange={e => { clear(); setCandidate(e.target.value); }}>{options}</select>
      </label>
      <button className="compare-primary" disabled={baseline === candidate} onClick={check}>
        {busy ? "Checking…" : "Check release"}
      </button>
    </fieldset>
    {candidate === baseline && <p>Choose two different results.</p>}
    {error && <p className="replay-error" role="alert">{error}</p>}
    {report && <section aria-label="Release report">
      <h4 role="status" className={report.status === "pass" ? "compare-save" : "compare-alert"}>
        {report.status === "pass" ? "Release checks passed" : "Block release"}
      </h4>
      <p>{report.evaluated} evaluated · {report.excluded} excluded · {report.regressions} with new failures
        {" "}· {report.improvements} newly passing · {report.critical_failures} critical failures</p>
      {report.reasons.length > 0 && <p>{report.reasons.join(". ")}.</p>}
      <div className="eval-table">
        <table className="grid">
          <thead><tr><th>Measure</th><th>Previous</th><th>Candidate</th></tr></thead>
          <tbody>{measures.map(([label, format]) =>
            <tr key={label}><th scope="row">{label}</th><td>{format(report.previous)}</td><td>{format(report.current)}</td></tr>
          )}</tbody>
        </table>
      </div>
      <ConfidenceSummary value={report.confidence} baseline="Previous" />
      <ThresholdResults report={report.thresholds} />
      {report.failures.length > 0 && <details open>
        <summary>Cases to review ({report.failures.length})</summary>
        <ol>{report.failures.map(row => <li key={row.case}>
          <a href={"#/evaluations?id=" + datasetId + "&version=" + version + "&case=" + (row.case - 1)}>
            Case {row.case}</a>
          {row.critical && <b className="compare-alert"> · Critical</b>}
          {row.incomplete && " · Incomplete response"}
          {row.failed.map(kind => <span key={kind}> · {kind} {row.newly_failed.includes(kind) ? "(new)" : "(existing)"}</span>)}
        </li>)}</ol>
      </details>}
    </section>}
    {candidate !== baseline && <details>
      <summary>Use in CI</summary>
      <p>Set AGENTICLEDGER_URL and a viewer token in AGENTICLEDGER_API_KEY on your runner. This command
        checks these saved results. Use fresh outputs to test a new build.</p>
      <code>{pin} --candidate {candidate}{baseline && " --baseline " + baseline}</code>
      <p>Exit 0 passes. Exit 1 blocks release. Exit 2 means the check could not run.</p>
    </details>}
  </details>;
}
