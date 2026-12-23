import { Activity, ChevronRight, CircleDollarSign, Flag } from "lucide-react";
import { fmtAgo, fmtNum, fmtUsd, plural, Run, runStatusInfo } from "../api";
import { amount, costLabel, ESTIMATE_LABEL, sumGroups } from "../cost";
import { LabelMark } from "../LabelMarks";
import { CostChart } from "../LedgerVisuals";
import { StopAllControl } from "../StopControls";
import { NextSteps } from "./Guide";

export const STATUS_LABEL: Record<Run["status"], string> = {
  running: "Running",
  flagged: "Flagged",
  complete: "Completion declared",
  ended: "Ended",
  stopped: "Calls blocked",
};

export default function RunOverview({ runs, projectFilter, onSelect, demo }: {
  runs: Run[]; projectFilter: string; onSelect: (id: string) => void; demo?: string;
}) {
  const scope = !projectFilter ? "All projects" : projectFilter === "__starred__" ? "Starred"
    : projectFilter.startsWith("run:") ? projectFilter.slice(4) : projectFilter;
  const spend = sumGroups(runs);
  const flagged = runs.filter(r => r.status === "flagged");
  const top = runs.filter(r => (amount(r) ?? 0) > 0)
    .sort((a, b) => (amount(b) ?? 0) - (amount(a) ?? 0)).slice(0, 8);

  return <div className="landing overview">
    <div className="landing-head">
      <div>
        <h2 className="page-title">Run overview</h2>
        <div className="landing-scope-top">{scope} · {plural(runs.length, "loaded run")}</div>
      </div>
      <StopAllControl />
    </div>
    <div className="landing-summary">
      <div className="ls-metric">
        <div className="ls-label"><CircleDollarSign size={16} aria-hidden />Spend</div>
        <div className="ls-value">{fmtUsd(amount(spend))}</div>
        {(!!spend.unpriced_calls || !!spend.estimated_cost_usd) && <small>{[
          spend.unpriced_calls ? plural(spend.unpriced_calls, "unpriced call") : "",
          spend.estimated_cost_usd ? ESTIMATE_LABEL : "",
        ].filter(Boolean).join(" · ")}</small>}
      </div>
      <div className="ls-metric">
        <div className="ls-label"><Activity size={16} aria-hidden />Model calls</div>
        <div className="ls-value">{fmtNum(spend.call_count)}</div>
      </div>
      <div className="ls-metric">
        <div className="ls-label"><Flag size={16} aria-hidden />Flagged runs</div>
        <div className="ls-value" style={{ color: flagged.length ? "var(--amber)" : undefined }}>{flagged.length}</div>
      </div>
    </div>
    {flagged.length > 0 && <button className="flag-action" onClick={() => onSelect(flagged[0].run_id)}>
      Inspect {flagged[0].label || flagged[0].run_id} · {plural(flagged[0].flagged_calls, "flagged call")} →
    </button>}
    <NextSteps demo={demo} />
    <div className="workspace-heading">
      <h3>Run activity</h3>
      <a href="#/reports">Spend by project and model →</a>
    </div>
    <div className="run-list">
      <div className="activity-row activity-head" aria-hidden>
        <span>Run</span><span>Status</span><span>Spend</span><span>Calls</span><span>Last activity</span>
      </div>
      {runs.map(r => <button key={r.run_id} className="activity-row" onClick={() => onSelect(r.run_id)}>
        <strong><LabelMark icon={r.icon} color={r.color} size={14} />{r.label || r.run_id}</strong>
        <span><span className={`badge ${r.status}`} title={runStatusInfo(r.status)}>{STATUS_LABEL[r.status] ?? r.status}</span></span>
        <span>{costLabel(r)}</span>
        <span>{fmtNum(r.call_count)}<span className="activity-unit"> calls</span></span>
        <span>{fmtAgo(r.last_call_at)}</span>
        <ChevronRight size={15} aria-hidden />
      </button>)}
    </div>
    {top.length >= 2 && <CostChart title="Where the money went · loaded runs" unit="Run"
      points={top.map(r => ({
        id: r.run_id, label: r.label || r.run_id, cost: amount(r), unpriced: r.unpriced_calls,
        detail: plural(r.call_count, "call"), tone: r.flagged_calls ? "flagged" : undefined,
        onOpen: () => onSelect(r.run_id),
      }))} />}
  </div>;
}
