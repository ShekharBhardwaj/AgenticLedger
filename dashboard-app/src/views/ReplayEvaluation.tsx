import ConfidenceSummary, { Confidence } from "./Confidence";
import { datasets, Revision, Thresholds } from "../datasets";
import { ThresholdFields, ThresholdReport, ThresholdResults, ThresholdSummary, thresholdValues } from "./Thresholds";
import { useEffect, useMemo, useState } from "react";
import { BatchJob, fmtUsd, post } from "../api";

interface Check {
  action_id: string;
  contains?: string;
  excludes?: string;
  expected_arguments?: Record<string, unknown>[];
  expected_tools?: string[];
  expected_json?: Record<string, unknown>;
}

export interface Evaluation {
  confidence?: Confidence | null;
  dataset?: Pick<Revision, "dataset_id" | "name" | "version" | "case_count">;
  thresholds: ThresholdReport;
  original_p95_latency_ms: number | null;
  replay_p95_latency_ms: number | null;
  regressions: number;
  improvements: number;
  evaluated: number;
  total: number;
  original_passed: number;
  replay_passed: number;
  original_quality: number | null;
  replay_quality: number | null;
  tools_evaluated: number;
  original_tools_correct: number;
  replay_tools_correct: number;
  original_cost_usd: number | null;
  replay_cost_usd: number | null;
  savings_usd: number | null;
  recommendation: "trial" | "keep" | "insufficient" | "review";
  reason: string;
  steps: {
    action_id: string;
    original_complete: boolean;
    replay_complete: boolean;
    original_passed: boolean;
    replay_passed: boolean;
    checks: { kind: "excludes" | "exact" | "contains" | "tools" | "json" | "response" | "arguments"; original: boolean; replay: boolean }[];
  }[];
}

interface Draft {
  text: string;
  excludes: string;
  args: string;
  tools: "ignore" | "none" | "names";
  names: string;
  json: string;
}

const empty: Draft = { text: "", excludes: "", args: "", tools: "ignore", names: "", json: "" };
const configured = (d: Draft) => !!(d.text.trim() || d.excludes.trim() || d.tools !== "ignore" || d.json.trim());
const percent = (n: number | null) => n == null ? "Not assessed" : `${Number((n * 100).toFixed(1))}%`;
const fraction = (n: number, total: number) => total ? `${n} / ${total}` : "Not assessed";
const costPerPass = (cost: number | null, passed: number) =>
  !passed ? "No passes" : cost == null ? "Unknown cost" : fmtUsd(cost / passed);

function makeCheck(action_id: string, draft: Draft, step: number) {
  const check: Check = { action_id };
  if (draft.text.trim()) check.contains = draft.text;
  if (draft.excludes.trim()) check.excludes = draft.excludes;
  if (draft.tools === "none") check.expected_tools = [];
  if (draft.tools === "names") {
    const names = draft.names.split(",").map((s) => s.trim());
    if (names.some((n) => !n)) throw new Error(`Enter the tool names for step ${step}.`);
    check.expected_tools = names;
    if (draft.args.trim()) {
      try { check.expected_arguments = JSON.parse(draft.args); }
      catch { throw new Error(`Enter one JSON array of tool arguments for step ${step}.`); }
    }
  }
  if (draft.json.trim()) {
    try {
      const obj = JSON.parse(draft.json);
      if (!obj || typeof obj !== "object" || Array.isArray(obj) || !Object.keys(obj).length) throw new Error();
      check.expected_json = obj;
    } catch {
      throw new Error(`Enter a nonempty JSON object for step ${step}.`);
    }
  }
  return check;
}

const verdict = { review: "Review both answers", trial: "Trial the replay model", keep: "Keep the original model", insufficient: "Insufficient evidence" };
const latency = (ms: number | null) => ms == null ? "Unknown" : Number(ms.toFixed(2)) + " ms";
const labels = { excludes: "Forbidden phrase check", exact: "Answer", response: "Response", arguments: "Arguments", contains: "Text", tools: "Tools", json: "JSON" };

export function EvaluationResult({ result: r, model, indices, select, reference }: {
  reference: boolean;
  result: Evaluation; model: string; indices: Map<string, number>; select: (id: string) => void;
}) {
  return <section aria-label="Replay evaluation results" className="eval-result">
    <h4 role="status">{verdict[r.recommendation]}</h4>
    <p>{r.reason} No model settings were changed.</p>
    <ThresholdResults report={r.thresholds} />
    <ConfidenceSummary value={r.confidence} metric={reference ? "agreement" : "success"} />
    <div className="muted">Evaluated {r.evaluated} of {r.total} steps. A step passes when all of its checks pass.</div>
    {(r.regressions > 0 || r.improvements > 0) && <p>{r.regressions} newly failing · {r.improvements} newly passing</p>}
    <div className="eval-table">
      <table className="grid">
        <thead><tr><th>Measure</th><th>Original</th><th>{model}</th></tr></thead>
        <tbody>
          <tr><th>{reference ? "Matching steps" : "Task success"}</th><td>{fraction(r.original_passed, r.evaluated)}</td><td>{fraction(r.replay_passed, r.evaluated)}</td></tr>
          <tr><th>{reference ? "Checks matched" : "Quality · checks passed"}</th><td>{percent(r.original_quality)}</td><td>{percent(r.replay_quality)}</td></tr>
          <tr><th>{reference ? "Tool selection matches" : "Tool selection accuracy"}</th><td>{fraction(r.original_tools_correct, r.tools_evaluated)}</td><td>{fraction(r.replay_tools_correct, r.tools_evaluated)}</td></tr>
          <tr><th>P95 latency</th><td>{latency(r.original_p95_latency_ms)}</td><td>{latency(r.replay_p95_latency_ms)}</td></tr>
          <tr><th>Evaluated cost</th><td>{fmtUsd(r.original_cost_usd)}</td><td>{fmtUsd(r.replay_cost_usd)}</td></tr>
          <tr><th>Cost per passed step</th><td>{costPerPass(r.original_cost_usd, r.original_passed)}</td><td>{costPerPass(r.replay_cost_usd, r.replay_passed)}</td></tr>
        </tbody>
      </table>
    </div>
    <p>{r.savings_usd == null ? "Savings unavailable for this set of calls."
      : r.savings_usd === 0 ? "Same recorded cost."
      : `Replay costs ${fmtUsd(Math.abs(r.savings_usd))} ${r.savings_usd > 0 ? "less" : "more"}.`}</p>
    <details>
      <summary>Step results</summary>
      <div className="eval-table">
        <table className="grid">
          <thead><tr><th>Step</th><th>Original</th><th>{model}</th></tr></thead>
          <tbody>{r.steps.map((s) => <tr key={s.action_id}>
            <td><button type="button" className="link-btn" onClick={() => select(s.action_id)}>Step {indices.get(s.action_id)}</button></td>
            {(["original", "replay"] as const).map((side) => <td key={side}>
              <strong>{s[side === "original" ? "original_passed" : "replay_passed"] ? "Pass" : "Fail"}</strong>
              {s[side === "original" ? "original_complete" : "replay_complete"] === false && <div>Incomplete response</div>}
              <div className="muted">{s.checks.map((c) => `${labels[c.kind]} ${c[side] ? "passed" : "failed"}`).join(" · ")}</div>
            </td>)}
          </tr>)}</tbody>
        </table>
      </div>
    </details>
  </section>;
}

/** These ad hoc checks stay in this job's panel. Only the recorded
 *  responses are evaluated, so no replay request or model key is needed. */
export default function ReplayEvaluation({ job }: { job: BatchJob }) {
  const eligible = useMemo(() => job.steps.filter((s) => s.status === "ok"), [job]);
  const indices = useMemo(() => new Map(job.steps.map((s, i) => [s.original_action_id, i + 1])), [job]);
  const [expanded, setExpanded] = useState(false);
  const [selected, setSelected] = useState(eligible[0]?.original_action_id ?? "");
  const [drafts, setDrafts] = useState(new Map<string, Draft>());
  const [result, setResult] = useState<Evaluation | null>(null);
  const [referenceResult, setReferenceResult] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [available, setAvailable] = useState<Revision[]>([]);
  const [datasetId, setDatasetId] = useState("");
  useEffect(() => {
    let active = true;
    post<Revision[]>(datasets + "/matches", { action_ids: eligible.map(s => s.original_action_id) })
      .then(items => { if (active) setAvailable(items); })
      .catch(() => { if (active) setError("Could not load verified datasets."); });
    return () => { active = false; };
  }, [eligible]);
  const chosen = available.find(d => d.dataset_id === datasetId) ?? available[0];
  const step = eligible.find((s) => s.original_action_id === selected);
  if (!step) return null;
  const draft = drafts.get(selected) ?? empty;
  const change = (patch: Partial<Draft>, copy = false) => {
    const next = new Map(drafts);
    const value = { ...draft, ...patch };
    if (configured(value)) next.set(selected, value);
    else next.delete(selected);
    if (copy) for (const s of eligible) {
      if (!next.has(s.original_action_id)) next.set(s.original_action_id, value);
    }
    setDrafts(next);
    setResult(null);
    setError("");
  };
  const evaluate = async (reference = false, dataset?: Revision, thresholds?: Thresholds) => {
    setError("");
    setBusy(true);
    setResult(null);
    setReferenceResult(reference);
    try {
      const checks = dataset ? [] : reference
        ? eligible.map((s) => ({ action_id: s.original_action_id, reference: true }))
        : Array.from(drafts, ([id, values]) => makeCheck(id, values, indices.get(id)!));
      const data = await post<Evaluation>(`/api/replay/jobs/${encodeURIComponent(job.job_id)}/evaluate`,
        dataset ? { dataset_id: dataset.dataset_id, version: dataset.version } : { checks, thresholds });
      setResult(data);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Evaluation failed.");
    } finally {
      setBusy(false);
    }
  };
  const looksLikeJson = /^\s*\{/.test(draft.text);
  const tools = step.score?.orig_tools || [];
  return <div className="eval-panel">
    {chosen && <>
      <h4>Check both models against a verified outcome</h4>
      <div className="compare-row">
        <select aria-label="Verified dataset" disabled={busy} value={chosen.dataset_id}
          onChange={e => { setDatasetId(e.target.value); setResult(null); }}>
          {available.map(d => <option key={d.dataset_id} value={d.dataset_id}>{d.name} · v{d.version}</option>)}
        </select>
        <button className="compare-primary" disabled={busy} onClick={() => evaluate(false, chosen)}>Check against dataset</button>
        <a href={"#/evaluations?id=" + chosen.dataset_id + "&version=" + chosen.version}>Review cases</a>
      </div>
      <ThresholdSummary values={chosen.thresholds} />
      <p>Only verified cases linked to completed steps in this replay count.</p>
    </>}
    <div className="compare-title">
      <h4>Use the original as the expected answer</h4>
      <button className="compare-primary" disabled={busy} onClick={() => evaluate(true)}>
        Check against original
      </button>
    </div>
    <p>Check for identical text, tool order and arguments on every replayed step.
      JSON formatting can differ. Use custom checks if other wording is acceptable.</p>
    <details open={expanded} onToggle={(e) => setExpanded(e.currentTarget.open)}>
      <summary>Advanced evaluation criteria</summary>
      <form onSubmit={e => {
        e.preventDefault();
        void evaluate(false, undefined, thresholdValues(new FormData(e.currentTarget)));
      }}>
        <p>Choose only what matters to your task. These checks use saved responses and are discarded when you leave.</p>
        <fieldset disabled={busy}>
          <label>Step to evaluate
            <select value={selected} onChange={(e) => { setSelected(e.target.value); setError(""); }}>
              {eligible.map((s) => <option key={s.original_action_id} value={s.original_action_id}>
                Step {indices.get(s.original_action_id)} · {s.score?.orig_tools.join(", ") || "Response"}
                {drafts.has(s.original_action_id) ? " · configured" : ""}
              </option>)}
            </select>
          </label>
          <div className="replay-grid">
            <div>Original preview<pre>{step.original_content || tools.join(", ") || "No text"}</pre></div>
            <div>Replay preview<pre>{step.replay_content || step.score?.replay_tools.join(", ") || "No text"}</pre></div>
          </div>
          <p className="muted">Choose only what matters for this step. Use a phrase for prose or JSON fields for structured replies.
            Leave unused fields empty. Choose <b>No tools</b> only when a tool call should fail the step.</p>
          <label>Required text · a phrase to look for
            <input value={draft.text} placeholder="e.g. return approved" onChange={(e) => change({ text: e.target.value })} />
          </label>
          {looksLikeJson ? <div className="json-advice" role="status">
            This looks like JSON. Text checks also match spaces and punctuation.{" "}
            <button type="button" className="link-btn" disabled={!!draft.json.trim()}
              onClick={() => change({ json: draft.text, text: "" })}>Move to JSON fields</button>
          </div> : <span className="muted">Matches a phrase anywhere, ignoring capitalization.</span>}
          <label>Forbidden phrase (optional)
            <input value={draft.excludes} onChange={e => change({ excludes: e.target.value })} />
          </label>
          <label>Expected tools
            <select value={draft.tools} onChange={(e) => change({ tools: e.target.value as Draft["tools"] })}>
              <option value="ignore">Any tools are fine</option>
              <option value="none">No tools</option>
              <option value="names">Require specific tools</option>
            </select>
          </label>
          {draft.tools === "names" && <label>Tool names, separated by commas
            <input value={draft.names} onChange={(e) => change({ names: e.target.value })} />
          </label>}
          {draft.tools === "names" && <label>Exact tool arguments (optional)
            <textarea rows={2} value={draft.args} placeholder='[{"order_id":"4821"}]' onChange={e => change({ args: e.target.value })} />
            <span className="muted">Enter a JSON array with one object per tool in order. Leave empty to check names only.</span>
          </label>}
          {tools.length > 0 && <button type="button" className="link-btn"
            onClick={() => change({ tools: "names", names: tools.join(", ") })}>Use original tool names · {tools.join(", ")}</button>}
          <label>Required JSON fields · structured responses only
            <textarea rows={2} placeholder='Example: {"status":"delivered"}' value={draft.json}
              onChange={(e) => change({ json: e.target.value })} />
          </label>
          <div className="muted">Checks field values, ignoring extra fields, spacing and key order.</div>
          <details onChange={() => { setResult(null); setError(""); }}>
            <summary>Replay thresholds for these checks</summary>
            <ThresholdFields />
          </details>
          <div className="replay-controls">
            <button type="button" className="link-btn" disabled={!configured(draft)}
              onClick={() => change(empty)}>Clear step</button>
            {eligible.length > 1 && <button type="button" className="link-btn"
              disabled={!configured(draft) || drafts.size === eligible.length}
              onClick={() => change({}, true)}>Apply to unchecked steps</button>}
            <button type="submit" className="compare-primary" disabled={!drafts.size}>
              {busy ? "Evaluating…" : "Evaluate checks"}
            </button>
            <span className="muted">{drafts.size} / {eligible.length} replayed steps configured</span>
          </div>
        </fieldset>
      </form>
    </details>
    {error && <div className="replay-error" role="alert">{error}</div>}
    {result && <>
      <strong className="result-source">{result.dataset ? "Checked against " + result.dataset.name + " · v" + result.dataset.version : referenceResult ? "Checked against the original" : "Checked against your criteria"}</strong>
      <EvaluationResult result={result} reference={referenceResult} model={job.model} indices={indices}
        select={(id) => { setSelected(id); setExpanded(true); }} />
    </>}
  </div>;
}
