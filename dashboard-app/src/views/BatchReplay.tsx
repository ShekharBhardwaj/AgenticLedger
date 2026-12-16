import ReplayEvaluation from "./ReplayEvaluation";
import { costLabel } from "../cost";
import { useEffect, useRef, useState } from "react";
import {
  BatchJob, getReplayJob, JobSummary, listReplayJobs, replayModels, replayTargets,
  ReplayTarget, startBatchReplay,
} from "../api";

/** 0.8 flagship — test-drive another model on the whole journey.
 *  Each step re-sends the ORIGINAL captured inputs and grades the answer:
 *  an honest moment-by-moment comparison, not a pretend re-run. */
export default function BatchReplay({ scope, refId, onOpenSession, numberOf }: {
  scope: "run" | "session"; refId: string;
  onOpenSession?: (sid: string) => void;
  numberOf?: (originalActionId: string) => number | null;
}) {
  const [open, setOpen] = useState(false);
  const [targets, setTargets] = useState<ReplayTarget[]>([]);
  const [provider, setProvider] = useState(
    localStorage.getItem("agenticledger.replay.dest") ?? "auto");
  const [model, setModel] = useState("");
  const [models, setModels] = useState<string[]>([]);
  const [job, setJob] = useState<BatchJob | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [visibleSteps, setVisibleSteps] = useState(40);
  const [starting, setStarting] = useState(false);
  const [history, setHistory] = useState<JobSummary[]>([]);
  const [reportId, setReportId] = useState("");
  const timer = useRef<number | undefined>(undefined);
  // Selection generation: switching to another run/session must fully reset
  // this panel — without it, session A's report card (full call contents)
  // kept rendering on session B, which read as B showing A's calls. The
  // counter also lets in-flight polls from the previous selection expire
  // instead of resurrecting the old card.
  const gen = useRef(0);

  useEffect(() => {
    gen.current += 1;
    window.clearTimeout(timer.current);
    setJob(null);
    setHistory([]);
    setReportId("");
    setError(null);
    setShowAll(false);
    setStarting(false);
    setVisibleSteps(40);
    setOpen(false);
    const myGen = gen.current;
    // A finished report card should find the reader: if one exists for THIS
    // run/session, open the panel and show it without being asked.
    listReplayJobs({ scope, refId })
      .then((r) => {
        if (gen.current !== myGen) return;
        setHistory(r.jobs);
        const last = r.jobs[r.jobs.length - 1];
        if (last) { setOpen(true); selectReport(last.job_id); }
      })
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scope, refId]);

  useEffect(() => {
    if (!open) return;
    replayTargets().then((r) => setTargets(r.targets)).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  useEffect(() => {
    const t = targets.find((x) => x.provider === provider);
    if (!t) { setModels([]); return; }
    let active = true;
    replayModels(provider)
      .then((r) => {
        if (!active) return;
        setModels(r.models);
        if (t.local && r.models.length > 0) setModel((cur) => cur || r.models[0]);
      })
      .catch(() => { if (active) setModels([]); });
    return () => { active = false; };
  }, [provider, targets]);

  useEffect(() => () => {
    gen.current++;
    window.clearTimeout(timer.current);
  }, []);

  const poll = (jobId: string, g: number) => {
    getReplayJob(jobId)
      .then((j) => {
        if (gen.current !== g) return;  // selection changed while in flight
        setStarting(false);
        setHistory((jobs) => jobs.some((x) => x.job_id === j.job_id) ? jobs : [...jobs, {
          job_id: j.job_id, scope: j.scope, ref_id: j.ref_id, status: j.status,
          model: j.model, replay_session_id: j.replay_session_id,
        }]);
        setJob(j);
        if (j.status !== "done") {
          timer.current = window.setTimeout(() => poll(jobId, g), 1000);
        }
      })
      .catch((e) => { if (gen.current === g) { setStarting(false); setError(e.message); } });
  };

  const selectReport = (id: string) => {
    if (!id) return;
    const g = ++gen.current;
    window.clearTimeout(timer.current);
    setReportId(id);
    setJob(null);
    setShowAll(false);
    setVisibleSteps(40);
    setError(null);
    poll(id, g);
  };

  const run = () => {
    if (starting || job?.status === "running") return;
    setReportId("");
    const g = ++gen.current;
    window.clearTimeout(timer.current);
    setStarting(true);
    setShowAll(false);
    setVisibleSteps(40);
    setError(null);
    setJob(null);
    startBatchReplay({
      [scope === "run" ? "run_id" : "session_id"]: refId,
      model: model.trim(),
      ...(provider !== "auto" ? { provider } : {}),
    })
      .then((r) => {
        if (gen.current === g) { setReportId(r.job_id); poll(r.job_id, g); }
      })
      .catch((e) => {
        if (gen.current === g) { setStarting(false); setError(e.message); }
      });
  };

  if (!open) {
    return (
      <button className="link-btn" onClick={() => setOpen(true)}
              title="Re-run every step of this on another model and get a report card">
        ⟳ Replay whole {scope}
      </button>
    );
  }

  const report = job?.report;
  const steps = (job?.steps ?? []).map((step, index) => ({ step, index }));
  const changed = steps.filter(({ step: s }) => s.status !== "ok" || !s.score?.match
    || s.score.tool_sequence_match === false || s.score.tool_arguments_match === false);
  const shown = showAll ? steps : changed;

  return (
    <div className="replay-panel">
      <div className="replay-controls">
        <select className="replay-provider" aria-label="Replay destination" value={provider}
                onChange={(e) => { setProvider(e.target.value);
                  localStorage.setItem("agenticledger.replay.dest", e.target.value); }}>
          <option value="auto">auto</option>
          {targets.map((t) => (
            <option key={t.provider} value={t.provider}>
              {t.local ? `local · ${t.host}` : `${t.provider} · ${t.host}`}
            </option>
          ))}
        </select>
        <input className="replay-model" aria-label="Replay model" placeholder="Model to replay"
               value={model} list={models.length ? "batch-models" : undefined}
               onChange={(e) => setModel(e.target.value)} />
        {models.length > 0 && (
          <datalist id="batch-models">
            {models.map((m) => <option key={m} value={m} />)}
          </datalist>
        )}
        <button className="link-btn" disabled={!model.trim() || starting || job?.status === "running"}
                onClick={run}>
          {starting || job?.status === "running" ? "Replaying…" : `Replay whole ${scope}`}
        </button>
        <button className="link-btn" onClick={() => setOpen(false)}>Close</button>
        <span className="muted">
          Each step sends its original inputs to the selected model. Provider charges may apply.
        </span>
      </div>
      {history.length > 0 && <label className="replay-controls">
        Saved replay
        <select className="replay-provider" value={reportId} disabled={starting}
                onChange={(e) => selectReport(e.target.value)}>
          {!history.some((x) => x.job_id === reportId) && <option value="">Select a replay</option>}
          {history.map((h, i) => <option key={h.job_id} value={h.job_id}>
            {i + 1} · {h.model} · {h.job_id.slice(-8)}
          </option>)}
        </select>
      </label>}
      {error && <div className="replay-error" role="alert">{error}
        {reportId && <button className="link-btn" onClick={() => selectReport(reportId)}>Retry report</button>}
      </div>}
      {reportId && !job && !error && <div role="status">Loading replay…</div>}

      {job && (
        <div className="batch-progress">
          <div className="batch-bar">
            <div className="batch-bar-fill"
                 style={{ width: `${(100 * job.done) / Math.max(job.total, 1)}%` }} />
          </div>
          <span className="muted">{job.done} / {job.total} steps</span>
        </div>
      )}

      {job?.error && <div role="alert">{job.error}</div>}
      {report && (
        <div className="report-card">
          <div className="report-headline">
            {report.matched} / {report.replayed} responses matched the original tool sets
            {report.cancelled > 0 && (
              <span className="rc-failed"> · {report.cancelled} cancelled</span>
            )}
            {report.failed > 0 && <span className="rc-failed"> · {report.failed} failed</span>}
            {report.skipped > 0 && (
              <span className="muted" title="metadata-only captures have no stored messages to replay">
                {" "}· {report.skipped} not replayable
              </span>
            )}
          </div>
          <div className="muted" style={{ maxWidth: 720 }}>
            A match requires an answer and the same set of tool names. The replay used recorded inputs
            and did not execute tools. Use task checks below to assess correctness.
          </div>
          <div className="muted">
            {report.replayed > 0 && <>{costLabel({
              cost_usd: report.replay_cost_usd, call_count: report.replayed, unpriced_calls: report.replay_unpriced_calls,
            })} on {job!.model} vs{" "}</>}
            {costLabel({
              cost_usd: report.original_cost_usd, call_count: job!.steps.length, unpriced_calls: report.original_unpriced_calls,
            })} original
            {onOpenSession && report.replayed > 0 && (
              <>
                {" · "}
                <button className="link-btn" style={{ marginTop: 0 }}
                        onClick={() => onOpenSession(job!.replay_session_id)}>
                  open replay session
                </button>
              </>
            )}
          </div>
          {job && report.replayed > 0 && <ReplayEvaluation key={job.job_id} job={job} />}
          {steps.length > 0 && (
            <div className="muted" style={{ marginTop: 8 }}>
              {changed.length} steps with missing responses, different tool calls or incomplete replay.
              {steps.length > changed.length && (
                <button className="link-btn" style={{ marginTop: 0 }}
                        onClick={() => { setShowAll(!showAll); setVisibleSteps(40); }}>
                  {showAll ? "Show differences only" : "Show all steps"}
                </button>
              )}
            </div>
          )}
          {shown.length > 0 && <p className="muted">Text overlap measures shared tokens.
            Review the response previews and the task checks for accuracy.</p>}
          {shown.slice(0, visibleSteps).map(({ step: st, index }) => (
            <div key={st.original_action_id} className="fumble">
              <div className="fumble-head">
                <span className="mono" title="the call this row grades, same number as in the Calls list">
                  {numberOf ? `call #${numberOf(st.original_action_id) ?? index + 1}` : `step ${index + 1}`}
                </span>
                {st.status !== "ok" ? (
                  <span className="badge error">{st.status}</span>
                ) : st.score?.match ? (
                  <span className="badge complete">same tool set</span>
                ) : (
                  <span className="badge flagged">
                    {st.score?.tool_verdict === "orig-only" ? "dropped the tools"
                      : st.score?.tool_verdict === "replay-only" ? "invented tools"
                      : st.score?.tool_verdict === "different" ? "different tools"
                      : "no answer"}
                  </span>
                )}
                {st.score && st.score.tool_verdict !== "same" && (
                  <span className="muted mono">
                    {st.score.orig_tools.join(",") || "—"} → {st.score.replay_tools.join(",") || "—"}
                  </span>
                )}
              </div>
              {st.score && <div className="replay-stats">
                Text overlap {st.score.text_similarity == null ? "unavailable" : `${Math.round(100 * st.score.text_similarity)}%`}
                {st.score.tool_sequence_match != null &&
                  ` · Tool order ${st.score.tool_sequence_match ? "matches" : "differs"}`}
                {st.score.tool_arguments_match != null &&
                  ` · Arguments ${st.score.tool_arguments_match ? "match" : "differ"}`}
              </div>}
              {st.reason && <div className="muted">{st.reason}</div>}
              {st.status === "ok" && (
                <div className="replay-grid">
                  <div>
                    <div className="muted mono">{st.original_model} (original, really ran)</div>
                    <pre>{st.original_content?.trim()
                      || (st.score?.orig_tools.length
                        ? `(no text; called: ${st.score.orig_tools.join(", ")})`
                        : "(no text)")}</pre>
                  </div>
                  <div>
                    <div className="muted mono">{job!.model} (replay: answer only, nothing executed)</div>
                    <pre>{st.replay_content?.trim()
                      || (st.score?.replay_tools.length
                        ? `(no text; would have called: ${st.score.replay_tools.join(", ")})`
                        : "(no answer at all)")}</pre>
                  </div>
                </div>
              )}
            </div>
          ))}
          {shown.length > visibleSteps &&
            <button className="link-btn" onClick={() => setVisibleSteps((n) => n + 40)}>Show more steps</button>}
        </div>
      )}
    </div>
  );
}
