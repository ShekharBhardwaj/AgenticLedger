import { useRef, useState } from "react";
import AnswerReview from "./AnswerReview";
import { BatchJob, BatchStep, fmtUsd, plural } from "../api";
import { costLabel } from "../cost";
import ReplayEvaluation, { EvaluationResult } from "./ReplayEvaluation";

function difference(s: BatchStep) {
  if (s.status !== "ok") return s.status;
  if (s.original_complete === false || s.replay_complete === false) return "Incomplete response";
  if (!s.score?.answered) return "No answer";
  if (!s.score.match) return "Tools changed";
  if (s.score.tool_sequence_match === false) return "Tool order or count changed";
  if (s.score.tool_arguments_match === false) return "Arguments changed";
  if (s.score.orig_tools.length && s.score.tool_arguments_match == null) return "Arguments unavailable";
  if (s.score.response_match === false) return "Answer changed";
  if (s.score.response_match == null) return "Review output";
  return "";
}

// Highlight the changed span without attempting a semantic judgment.
function highlight(value: string, other?: string | null) {
  if (!other || value === other) return value;
  const words = value.split(/(\s+)/), baseline = other.split(/(\s+)/);
  let start = 0, end = 0;
  const limit = Math.min(words.length, baseline.length);
  while (start < limit && words[start] === baseline[start]) start++;
  while (end < limit - start && words[words.length - 1 - end] === baseline[baseline.length - 1 - end]) end++;
  return <>{words.slice(0, start).join("")}
    <mark>{words.slice(start, words.length - end).join("")}</mark>{words.slice(words.length - end).join("")}</>;
}

function response(step: BatchStep, source: boolean) {
  const tools = source ? step.score?.orig_tools : step.score?.replay_tools;
  const value = source ? step.original_content : step.replay_content;
  const clipped = source ? step.original_clipped : step.replay_clipped;
  const complete = source ? step.original_complete : step.replay_complete;
  return <div>
    {tools?.length ? <div className="tool-names">{tools.join(", ")}</div> : null}
    {value && <div className="compare-answer">
      {step.score?.response_match === false
        ? highlight(value, source ? step.replay_content : step.original_content) : value}
      {clipped && "… (preview)"}
    </div>}
    {!tools?.length && !value && "No response"}
    {complete === false && <span className="compare-alert">Incomplete</span>}
  </div>;
}

function latency(steps: BatchStep[], source: boolean) {
  let total = 0;
  for (const step of steps) {
    const ms = source ? step.original_latency_ms : step.replay_latency_ms;
    if (ms == null) return "Unknown";
    total += ms;
  }
  return steps.length ? Math.round(total / steps.length) + " ms" : "—";
}

export default function ReplayReport({ job, onOpenSession, numberOf }: {
  job: BatchJob; onOpenSession?: (sid: string) => void;
  numberOf?: (id: string) => number | null;
}) {
  const [reviewing, setReviewing] = useState("");
  const [onlyChanges, setOnlyChanges] = useState(false);
  const [limit, setLimit] = useState(20);
  const report = job.report!;
  const dataset = job.scope === "dataset";
  const indices = new Map(job.steps.map((s, i) => [s.original_action_id, i + 1]));
  const grades = new Map(job.evaluation?.steps.map(s => [s.action_id, s]));
  const articles = useRef(new Map<string, HTMLElement>());
  const showStep = (id: string) => {
    setOnlyChanges(false);
    setLimit(current => Math.max(current, indices.get(id) || 0));
    requestAnimationFrame(() => articles.current.get(id)?.scrollIntoView({ block: "center" }));
  };
  const steps = job.steps.map((step, index) => ({ step, index, change: difference(step) }));
  const changed = steps.filter((s) => s.change);
  const shown = onlyChanges ? changed : steps;
  const total = job.initial_total ?? job.total;
  const complete = total > 0 && report.replayed === total && job.initial_total != null &&
    job.steps.every((s) => s.status === "ok" && s.original_complete && s.replay_complete && s.score?.answered);
  const a = report.original_cost_usd, b = report.replay_cost_usd;
  const priced = complete && !report.original_unpriced_calls && !report.replay_unpriced_calls
    && a != null && b != null;
  const originalModels = [...new Set(job.steps.map((s) => s.original_model).filter(Boolean))];
  const matched = job.steps.filter((s) => s.status === "ok");
  const heading = !complete ? "Partial comparison" : changed.length ?
    plural(changed.length, "step") + " to review" : "Recorded outputs match";
  const price = (value: number | null, count: number, unknown?: number) => count
    ? costLabel({ cost_usd: value, call_count: count, unpriced_calls: unknown }) : "—";

  return <section className="report-card" aria-label="Automatic comparison">
    {dataset && <div className="eval-panel">
      <h3>{job.evaluation?.dataset?.name || "Dataset"} · v{job.dataset_version}</h3>
      {job.evaluation && <EvaluationResult result={job.evaluation} model={job.model} indices={indices}
        select={showStep} reference={false} />}
      {job.evaluation_error && <p role="alert">{job.evaluation_error}</p>}
    </div>}
    <div className="compare-title"><h3>{heading}</h3>
      {priced && a !== b && <strong className={a > b ? "compare-save" : "compare-alert"}>
        {a > 0 && Math.abs(a - b) / a >= .005 && !(b > 0 && b / a < .005)
          ? Math.round(Math.abs(a - b) * 100 / a) + "%" :
          fmtUsd(Math.abs(a - b))} {a > b ? "lower cost" : "higher cost"}
      </strong>}
    </div>
    <p>{report.replayed} of {total} steps replayed on {job.model}.
      {job.initial_total == null && " Original batch size unknown."}
      {total > steps.length && " Some records are no longer available."}
      {report.failed > 0 && " " + report.failed + " failed."}
      {report.skipped > 0 && " " + report.skipped + " skipped."}
      {report.cancelled > 0 && " " + report.cancelled + " cancelled."}
      {!priced && " Savings unavailable."} Each step used the original context. No tools ran.</p>
    {job.steps[0]?.prompt_preview && <div className="compare-query">
      <small>Recorded request</small>{job.steps[0].prompt_preview}
    </div>}
    <div className="compare-matrix">
      <div className="compare-line compare-models">
        <span>Model</span>
        <b><small>Original</small>{originalModels.join(", ") || "Unknown"}</b>
        <b><small>Replay</small>{job.model}</b>
      </div>
      <div className="compare-line"><span>Recorded cost</span>
        <strong>{price(a, steps.length, report.original_unpriced_calls)}</strong>
        <strong>{price(b, report.replayed, report.replay_unpriced_calls)}</strong>
      </div>
      <div className="compare-line"><span>Avg. per call</span>
        <span>{latency(matched, true)}</span><span>{latency(matched, false)}</span>
      </div>
    </div>
    <div className="compare-note">Time is averaged across replayed calls. Similar wording can hide a different answer.</div>
    <div className="compare-title">
      <h4>Step comparison</h4>
      {changed.length > 0 && changed.length < steps.length && <button className="link-btn"
        onClick={() => { setOnlyChanges(!onlyChanges); setLimit(20); }}>
        {onlyChanges ? "Show all steps" : "Show changes only"}</button>}
    </div>
    {shown.slice(0, limit).map(({ step: s, index, change }) => {
      const score = s.score;
      const grade = grades.get(s.original_action_id);
      const number = numberOf?.(s.original_action_id);
      const tools = !!score && (score.orig_tools.length > 0 || score.replay_tools.length > 0);
      return <article key={s.original_action_id} ref={node => {
        if (node) articles.current.set(s.original_action_id, node);
        else articles.current.delete(s.original_action_id);
      }} className={"compare-step" + (change ? " changed" : "")}>
        <div className="compare-title">
          <strong>{number == null ? "Step " + (index + 1) : "Call #" + number} · {tools ? "Tool use" : "Response"}</strong>
          <span className={change ? "compare-alert" : "compare-save"}>{change || "Matches"}</span>
        </div>
        {dataset && s.source_session_id && <a
          href={"#/traces/" + encodeURIComponent(s.source_session_id) + "/calls/" + encodeURIComponent(s.original_action_id)}>
          Open original call · {s.source_session_id}</a>}
        {index > 0 && s.prompt_preview && s.prompt_preview !== job.steps[index - 1].prompt_preview &&
          <p>{s.prompt_preview}</p>}
        {grade && <div className={grade.replay_passed ? "compare-save" : "compare-alert"}>
          {grade.replay_passed ? "Verified checks passed" : "Failed checks · " +
            grade.checks.filter(c => !c.replay).map(c => c.kind).join(", ")}
        </div>}
        {s.reason && <p>{s.reason}</p>}
        {s.status === "ok" && <div className="replay-grid">
          <div><small>Original · {s.original_model}</small>{response(s, true)}</div>
          <div><small>Replay · {job.model}</small>{response(s, false)}</div>
        </div>}
        {score && <div className="replay-stats">
          {tools && score.tool_sequence_match != null && (score.tool_sequence_match ?
            "Same tools in order" : "Tool order differs")}
          {tools && score.tool_arguments_match != null && (score.tool_arguments_match ?
            " · Same arguments" : " · Different arguments")}
          {score.text_similarity != null && (tools ? " · " : "") + Math.round(score.text_similarity * 100) + "% text overlap"}
        </div>}
        {grade?.replay_complete && s.replay_content && grade.checks.some(c => ["contains", "exact", "json"].includes(c.kind)) &&
          <div className="answer-review">
            <button className="link-btn" aria-expanded={reviewing === s.original_action_id}
              onClick={() => setReviewing(reviewing === s.original_action_id ? "" : s.original_action_id)}>
              Review meaning
            </button>
            {reviewing === s.original_action_id &&
              <AnswerReview jobId={job.job_id} actionId={s.original_action_id} />}
          </div>}
      </article>;
    })}
    {shown.length > limit && <button className="link-btn" onClick={() => setLimit(limit + 20)}>Show more steps</button>}
    {!dataset && report.replayed > 0 && <ReplayEvaluation job={job} />}
    {onOpenSession && report.replayed > 0 &&
      <button className="link-btn" onClick={() => onOpenSession(job.replay_session_id)}>Open replay trace</button>}
  </section>;
}
