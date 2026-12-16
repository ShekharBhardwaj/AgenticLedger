import { useMemo, useState } from "react";
import { BatchJob, fmtUsd, post } from "../api";

interface Check {
  action_id: string;
  contains?: string;
  expected_tools?: string[];
  expected_json?: Record<string, unknown>;
}

interface Result {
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
  recommendation: "trial" | "keep" | "insufficient";
  reason: string;
  steps: {
    action_id: string;
    original_passed: boolean;
    replay_passed: boolean;
    checks: { kind: "contains" | "tools" | "json"; original: boolean; replay: boolean }[];
  }[];
}

interface Draft {
  text: string;
  tools: "ignore" | "none" | "names";
  names: string;
  json: string;
}

const empty: Draft = { text: "", tools: "ignore", names: "", json: "" };
const configured = (d: Draft) => !!(d.text.trim() || d.tools !== "ignore" || d.json.trim());
const percent = (n: number | null) => n == null ? "Not assessed" : `${Number((n * 100).toFixed(1))}%`;
const fraction = (n: number, total: number) => total ? `${n} / ${total}` : "Not assessed";
const costPerPass = (cost: number | null, passed: number) =>
  !passed ? "No passes" : cost == null ? "Unknown cost" : fmtUsd(cost / passed);

function makeCheck(action_id: string, draft: Draft, step: number) {
  const check: Check = { action_id };
  if (draft.text.trim()) check.contains = draft.text;
  if (draft.tools === "none") check.expected_tools = [];
  if (draft.tools === "names") {
    const names = draft.names.split(",").map((s) => s.trim());
    if (names.some((n) => !n)) throw new Error(`Enter the tool names for step ${step}.`);
    check.expected_tools = names;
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

const verdict = { trial: "Trial the replay model", keep: "Keep the original model", insufficient: "Insufficient evidence" };
const labels = { contains: "Text", tools: "Tools", json: "JSON" };

function EvaluationResult({ result: r, model, indices, select }: {
  result: Result; model: string; indices: Map<string, number>; select: (id: string) => void;
}) {
  return <section aria-label="Replay evaluation results" className="eval-result">
    <h4>{verdict[r.recommendation]}</h4>
    <p>{r.reason} No model settings were changed.</p>
    <div className="muted">Evaluated {r.evaluated} of {r.total} steps. A step passes when all of its checks pass.</div>
    <div className="eval-table">
      <table className="grid">
        <thead><tr><th>Measure</th><th>Original</th><th>{model}</th></tr></thead>
        <tbody>
          <tr><th>Task success</th><td>{fraction(r.original_passed, r.evaluated)}</td><td>{fraction(r.replay_passed, r.evaluated)}</td></tr>
          <tr><th>Quality · checks passed</th><td>{percent(r.original_quality)}</td><td>{percent(r.replay_quality)}</td></tr>
          <tr><th>Tool selection accuracy</th><td>{fraction(r.original_tools_correct, r.tools_evaluated)}</td><td>{fraction(r.replay_tools_correct, r.tools_evaluated)}</td></tr>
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
  const [result, setResult] = useState<Result | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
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
  const evaluate = async () => {
    setError("");
    setBusy(true);
    try {
      const checks = Array.from(drafts, ([id, values]) => makeCheck(id, values, indices.get(id)!));
      const data = await post<Result>(`/api/replay/jobs/${encodeURIComponent(job.job_id)}/evaluate`, { checks });
      setResult(data);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Evaluation failed.");
    } finally {
      setBusy(false);
    }
  };
  return <details className="eval-panel" onToggle={(e) => setExpanded(e.currentTarget.open)}>
    <summary>Evaluate task success, quality and cost</summary>
    {expanded && <>
      <p>Define what each response should contain. Checks compare the stored responses without another model call.
        They are discarded when you leave this replay.</p>
      <fieldset disabled={busy}>
        <label>Step to evaluate
          <select value={selected} onChange={(e) => setSelected(e.target.value)}>
            {eligible.map((s) => <option key={s.original_action_id} value={s.original_action_id}>
              Step {indices.get(s.original_action_id)} · {s.original_model}{drafts.has(s.original_action_id) ? " · configured" : ""}
            </option>)}
          </select>
        </label>
        <div className="muted">Original call <code>{selected}</code></div>
        <div className="replay-grid">
          <div>Original preview<pre>{step.original_content || step.score?.orig_tools.join(", ") || "No text"}</pre></div>
          <div>Replay preview<pre>{step.replay_content || step.score?.replay_tools.join(", ") || "No text"}</pre></div>
        </div>
        <label>Required text (case insensitive)
          <input value={draft.text} onChange={(e) => change({ text: e.target.value })} />
        </label>
        <label>Expected tools
          <select value={draft.tools} onChange={(e) => change({ tools: e.target.value as Draft["tools"] })}>
            <option value="ignore">Skip this check</option>
            <option value="none">No tools</option>
            <option value="names">Named tools</option>
          </select>
        </label>
        {draft.tools === "names" && <label>Tool names, separated by commas
          <input value={draft.names} onChange={(e) => change({ names: e.target.value })} />
        </label>}
        <label>Required JSON fields
          <textarea rows={2} placeholder='{"status":"complete"}' value={draft.json} onChange={(e) => change({ json: e.target.value })} />
        </label>
        <div className="muted">Additional JSON fields are allowed. Empty fields skip the corresponding checks.</div>
        <div className="replay-controls">
          <button type="button" className="link-btn" disabled={!configured(draft)} onClick={() => change(empty)}>Clear step</button>
          {eligible.length > 1 && <button type="button" className="link-btn"
            disabled={!configured(draft) || drafts.size === eligible.length} onClick={() => change({}, true)}>
            Apply to unchecked steps
          </button>}
          <button type="button" className="link-btn" disabled={!drafts.size} onClick={evaluate}>
            {busy ? "Evaluating…" : "Evaluate checks"}
          </button>
          <span className="muted">{drafts.size} / {eligible.length} replayed steps configured</span>
        </div>
      </fieldset>
      {error && <div className="replay-error" role="alert">{error}</div>}
      {result && <EvaluationResult result={result} model={job.model} indices={indices} select={setSelected} />}
    </>}
  </details>;
}
