import { useEffect, useRef, useState } from "react";
import { ArrowLeftRight, ChevronDown } from "lucide-react";
import {
  BatchJob, getReplayJob, JobSummary, listReplayJobs, post, startBatchReplay,
} from "../api";
import NewReplay from "./NewReplay";
import ReplayReport from "./ReplayReport";
import "./replay.css";

interface Props {
  scope: "run" | "session" | "dataset";
  version?: number;
  canEdit?: boolean;
  refId: string;
  onOpenSession?: (sid: string) => void;
  numberOf?: (originalActionId: string) => number | null;
}

export default function BatchReplay(props: Props) {
  const [open, setOpen] = useState(false);
  const dataset = props.scope === "dataset";
  return <section className="compare-box" aria-label={dataset ? "Dataset replay" : "Model comparison"}>
    <button className="compare-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
      <ArrowLeftRight size={16} aria-hidden /> {dataset ? "Replay dataset" : "Compare models"}
      <span>{dataset ? "Version " + props.version + " · Verified calls across traces" : "Review answers, tool calls and cost"}</span>
      <ChevronDown size={16} aria-hidden />
    </button>
    {open && <Comparison {...props} />}
  </section>;
}

/** Mounted only for the open scope. Closing cancels reads and polling, never a running job. */
function Comparison({ scope, refId, onOpenSession, numberOf, version, canEdit }: Props) {
  const [history, setHistory] = useState<JobSummary[]>([]);
  const [reportId, setReportId] = useState("");
  const [job, setJob] = useState<BatchJob | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [starting, setStarting] = useState(false);
  const [reload, setReload] = useState(0);
  const pending = useRef(false);
  const [cancelling, setCancelling] = useState("");
  const cancel = async (id: string) => {
    setCancelling(id);
    try {
      await post("/api/replay/jobs/" + encodeURIComponent(id) + "/cancel", {});
    } catch (e) {
      setCancelling("");
      setError(e instanceof Error ? e.message : "Could not stop this replay.");
    }
  };

  useEffect(() => {
    let active = true;
    setError("");
    setLoading(true);
    setJob(null);
    listReplayJobs({ scope, refId, version }).then(async ({ jobs }) => {
      if (!jobs.length && scope === "session" && refId.startsWith("replay-")) {
        jobs = (await listReplayJobs({ replaySessionId: refId })).jobs;
      }
      if (!active) return;
      setHistory(jobs);
      setReportId(jobs[jobs.length - 1]?.job_id ?? "");
    }).catch((e) => { if (active) setError(e.message); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [scope, refId, version, reload]);

  useEffect(() => {
    if (!reportId) return;
    let active = true;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const data = await getReplayJob(reportId);
        if (!active) return;
        setJob(data);
        if (data.status === "running") timer = window.setTimeout(poll, 1000);
      } catch (e) {
        if (active) setError(e instanceof Error ? e.message : "Could not read the comparison.");
      }
    };
    void poll();
    return () => { active = false; window.clearTimeout(timer); };
  }, [reportId, reload]);

  const select = (id: string) => {
    if (id === reportId) return;
    setJob(null);
    setError("");
    setReportId(id);
  };

  const run = async (model: string, provider: string, selection?: string) => {
    if (pending.current) return;
    pending.current = true;
    setStarting(true);
    setError("");
    try {
      const started = await startBatchReplay({
        [scope + "_id"]: refId, version, model, provider, selection,
      });
      setHistory((items) => [...items, { ...started, model, scope, ref_id: refId, status: "running" }]);
      select(started.job_id);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not start this replay.");
    } finally {
      pending.current = false;
      setStarting(false);
    }
  };

  const copy = history.some((item) => item.replay_session_id === refId) && scope === "session";
  if (loading) return <div role="status" className="compare-body">Looking for saved comparisons…</div>;
  return <div className="compare-body">
    {history.length > 0 && <div className="compare-row">
      <label>Saved replay
        <select value={reportId} disabled={starting} onChange={(e) => select(e.target.value)}>
          {!copy && <option value="">Choose a saved replay</option>}
          {history.map((h, i) => <option key={h.job_id} value={h.job_id}>
            {h.model} · Replay {i + 1}
          </option>)}
        </select>
      </label>
      {!copy && reportId && <button className="link-btn" disabled={job?.status === "running" || !job}
        onClick={() => select("")}>Compare another model</button>}
    </div>}
    {error && <div className="replay-error" role="alert">{error}{" "}
      <button className="link-btn" onClick={() => setReload((n) => n + 1)}>Reload comparisons</button>
    </div>}
    {!reportId && !copy && <NewReplay scope={scope} refId={refId} version={version} starting={starting} run={run} />}
    {reportId && !job && !error && <div role="status">Loading comparison…</div>}
    {job?.status === "running" && <div role="status" className="batch-progress">
      <progress value={job.done} max={Math.max(1, job.total)} /> Replaying {job.done} / {job.total} steps
      {job.scope === "dataset" && canEdit && (job.cancel_requested || cancelling === job.job_id
        ? <span> Stopping after the current request…</span>
        : <button className="link-btn" onClick={() => cancel(job.job_id)}>Cancel remaining cases</button>)}
    </div>}
    {job?.error && <div role="alert">{job.error}</div>}
    {job?.report && <ReplayReport key={job.job_id} job={job} numberOf={copy ? undefined : numberOf}
      onOpenSession={copy ? undefined : onOpenSession} />}
  </div>;
}
