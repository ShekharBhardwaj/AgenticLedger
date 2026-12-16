import { useEffect, useRef, useState } from "react";
import { ArrowLeftRight, ChevronDown } from "lucide-react";
import {
  BatchJob, ComparisonPreview, getReplayJob, JobSummary, listReplayJobs, post, startBatchReplay,
} from "../api";
import ModelComparison from "./ModelComparison";
import RegressionCheck from "./RegressionCheck";
import NewReplay from "./NewReplay";
import ReplayReport from "./ReplayReport";
import "./replay.css";

interface Props {
  scope: "run" | "session" | "dataset";
  version?: number;
  initialJob?: string;
  canEdit?: boolean;
  refId: string;
  onOpenSession?: (sid: string) => void;
  numberOf?: (originalActionId: string) => number | null;
}

export default function BatchReplay(props: Props) {
  const [open, setOpen] = useState(!!props.initialJob);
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

function groupFor(history: JobSummary[], job: JobSummary) {
  const id = job.comparison_id;
  return id && history.filter(j => j.comparison_id === id).length > 1 ? "group:" + id : job.job_id;
}

/** Mounted only for the open scope. Closing cancels reads and polling, never a running job. */
function Comparison({ scope, initialJob, refId, onOpenSession, numberOf, version, canEdit }: Props) {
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
      if (initialJob) {
        if (jobs.some(j => j.job_id === initialJob)) setReportId(initialJob);
        else setError("This saved replay is no longer available for this dataset version.");
        return;
      }
      const last = jobs[jobs.length - 1];
      setReportId(last && scope === "dataset" ? groupFor(jobs, last) : last?.job_id ?? "");
    }).catch((e) => { if (active) setError(e.message); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [scope, refId, version, reload, initialJob]);

  useEffect(() => {
    if (!reportId || reportId.startsWith("group:")) return;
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

  const compare = async (preview: ComparisonPreview) => {
    if (pending.current) return;
    pending.current = true;
    setStarting(true);
    setError("");
    try {
      const result = await post<{ comparison_id: string; jobs: JobSummary[] }>("/api/replay/compare", preview);
      setHistory(items => [...items, ...result.jobs]);
      select("group:" + result.comparison_id);
    } catch (e) {
      setError((e instanceof Error ? e.message : "Unable to start comparison.") +
        " Check saved replays before submitting again.");
    } finally {
      pending.current = false;
      setStarting(false);
    }
  };

  const groups = new Map<string, JobSummary[]>();
  const latest = new Map<string, JobSummary>();
  if (scope === "dataset") {
    for (const h of history) {
      const key = JSON.stringify([h.provider, h.model]);
      latest.delete(key);
      latest.set(key, h);
      if (h.comparison_id) {
        const id = "group:" + h.comparison_id;
        const entries = groups.get(id) ?? [];
        entries.push(h);
        groups.set(id, entries);
      }
    }
  }
  const multiple = reportId.startsWith("group:");
  const selected = reportId === "group:latest" ? Array.from(latest.values()).slice(-4) : groups.get(reportId);
  const copy = history.some((item) => item.replay_session_id === refId) && scope === "session";
  if (loading) return <div role="status" className="compare-body">Looking for saved comparisons…</div>;
  return <div className="compare-body">
    {history.length > 0 && <div className="compare-row">
      <label>Saved replay
        <select value={reportId} disabled={starting} onChange={(e) => select(e.target.value)}>
          {!copy && <option value="">Choose a saved replay</option>}
          {latest.size > 1 && <option value="group:latest">Latest per model (up to 4)</option>}
          {Array.from(groups.entries()).map(([id, members], i) => members.length > 1 &&
            <option key={id} value={id}>Comparison {i + 1} · {members.map(m => m.model).join(" / ")}</option>)}
          {history.map((h, i) => <option key={h.job_id} value={h.job_id}>
            {h.model} · Replay {i + 1}
          </option>)}
        </select>
      </label>
      {latest.size > 1 && reportId !== "group:latest" && <button className="link-btn" disabled={starting}
        onClick={() => select("group:latest")}>Compare saved models</button>}
      {!copy && reportId && <button className="link-btn" disabled={!multiple && (job?.status === "running" || !job)}
        onClick={() => select("")}>Compare another model</button>}
    </div>}
    {scope === "dataset" && version && history.length > 0 &&
      <RegressionCheck key={"regression:" + reportId} history={history} datasetId={refId} version={version} selected={reportId} />}
    {error && <div className="replay-error" role="alert">{error}{" "}
      <button className="link-btn" onClick={() => setReload((n) => n + 1)}>Reload comparisons</button>
    </div>}
    {!reportId && !copy && <NewReplay scope={scope} refId={refId} version={version} starting={starting} run={run} compare={compare} />}
    {multiple && selected && version && <ModelComparison key={reportId} datasetId={refId} version={version}
      history={history} initial={selected} canEdit={canEdit} select={select} />}
    {reportId && !multiple && !job && !error && <div role="status">Loading comparison…</div>}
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
