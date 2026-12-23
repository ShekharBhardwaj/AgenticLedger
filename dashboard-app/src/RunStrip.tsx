import PricingEvidence from "./PricingEvidence";
import { countedCost, ESTIMATE_LABEL, isEstimate, summarizeCost } from "./cost";
import { useMemo, useState } from "react";
import { fmtNum, fmtUsd, plural, Run, RunCall } from "./api";
import ProviderMark from "./views/ProviderMark";

/** The run itself on one time axis: the run as the root row, iterations
 *  as foldable groups, every call as a bar with its cost inline, and
 *  refusals, failures and flags marked on the row they happened in. The
 *  same visual language as a trace's Timeline, one level up, built from
 *  the slim call rows the run endpoints already serve. The Play button
 *  hands these same calls to the anatomy stage below. */

const fmtDur = (ms: number | null | undefined) => {
  if (ms == null) return "";
  if (ms >= 60_000) return `${(ms / 60_000).toFixed(1)} min`;
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.round(ms)} ms`;
};

const fmtClock = (iso: string | null) => {
  if (!iso) return "";
  return new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
};

function flagNames(call: RunCall): string[] {
  if (!call.loop_flags) return [];
  try {
    const parsed = JSON.parse(call.loop_flags);
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch {
    return call.loop_flags.split(",").map((f) => f.trim()).filter(Boolean);
  }
}

interface Row {
  key: string;
  kind: "root" | "iteration" | "call";
  name: string;
  depth: number;
  start: number;
  end: number;
  cost: number | null;
  unpriced: number;
  estimated: number;
  tokens: number;
  children: number;
  call?: RunCall;
  count?: number;
}

export default function RunStrip({ run, calls, onOpenSession, anatomyOpen, onToggleAnatomy }: {
  run: Run;
  calls: RunCall[];
  onOpenSession: (sessionId: string) => void;
  anatomyOpen: boolean;
  onToggleAnatomy: () => void;
}) {
  const [pricing, setPricing] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set());

  const { rows, t0, span, total, flagged } = useMemo(() => {
    const sorted = [...calls].sort((a, b) => +new Date(a.timestamp) - +new Date(b.timestamp));
    const startOf = (c: RunCall) => +new Date(c.timestamp);
    const endOf = (c: RunCall) => startOf(c) + (c.latency_ms ?? 0);
    const t0 = sorted.length ? Math.min(...sorted.map(startOf)) : 0;
    const tEnd = sorted.length ? Math.max(...sorted.map(endOf)) : 1;
    const span = Math.max(tEnd - t0, 1);
    const total = summarizeCost(sorted);
    const flagged = sorted.filter((c) => flagNames(c).length > 0).length;

    // Iterations in order of first appearance; a run that never tagged
    // iterations stays flat, with the calls straight under the root.
    const groups = new Map<string, RunCall[]>();
    for (const c of sorted) {
      const key = c.iteration == null ? "untagged" : String(c.iteration);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key)!.push(c);
    }
    const flat = groups.size === 1 && groups.has("untagged");

    const rows: Row[] = [{
      key: "root", kind: "root", name: run.label || run.run_id, depth: 0,
      start: t0, end: tEnd, ...total,
      tokens: sorted.reduce((n, c) => n + (c.tokens_in ?? 0) + (c.tokens_out ?? 0), 0),
      children: flat ? sorted.length : groups.size,
    }];
    for (const [key, members] of groups) {
      const depth = flat ? 1 : 2;
      if (!flat) {
        rows.push({
          key: `it:${key}`, kind: "iteration",
          name: key === "untagged" ? "untagged calls" : `Iteration ${key}`,
          depth: 1,
          start: Math.min(...members.map(startOf)), end: Math.max(...members.map(endOf)),
          ...summarizeCost(members),
          tokens: 0, children: members.length, count: members.length,
        });
      }
      for (const c of members) {
        const cost = countedCost(c);
        rows.push({
          key: c.action_id, kind: "call", name: c.model_id || "model call", depth,
          start: startOf(c), end: endOf(c), cost, unpriced: cost == null ? 1 : 0,
          estimated: isEstimate(c) ? cost ?? 0 : 0,
          tokens: (c.tokens_in ?? 0) + (c.tokens_out ?? 0), children: 0, call: c,
        });
      }
    }
    return { rows, t0, span, total, flagged };
  }, [calls, run.label, run.run_id]);

  const visible = useMemo(() => {
    const out: Row[] = [];
    const hidden: Array<{ depth: number }> = [];
    for (const r of rows) {
      while (hidden.length && hidden[hidden.length - 1].depth >= r.depth) hidden.pop();
      if (hidden.length) continue;
      out.push(r);
      if (collapsed.has(r.key) && r.children > 0) hidden.push({ depth: r.depth });
    }
    return out;
  }, [rows, collapsed]);

  if (calls.length === 0) return null;

  const toggle = (key: string) =>
    setCollapsed((cur) => { const next = new Set(cur); if (next.has(key)) next.delete(key); else next.add(key); return next; });

  return (
    <div className="runstrip">
      <div className="runstrip-head">
        <span className="timeline-summary muted">
          {plural(calls.length, "call")} over {fmtDur(span)} · {total.cost == null ? "Unknown cost" : fmtUsd(total.cost)}
          {total.unpriced > 0 && <span className="timeline-note">
            {total.cost == null
              ? ` · ${plural(total.unpriced, "unpriced call")}`
              : ` known · ${plural(total.unpriced, "unpriced call")} excluded`}
          </span>}
          {total.estimated > 0 && <span className="timeline-note"> · {ESTIMATE_LABEL}</span>}
          {flagged > 0 && <span className="timeline-note"> · {flagged} flagged</span>}
        </span>
        <span className="spacer" />
        <button className="link-btn" aria-expanded={anatomyOpen} onClick={onToggleAnatomy}>
          {anatomyOpen ? "Hide anatomy ▴" : "Play anatomy ▸"}
        </button>
      </div>
      <div className="timeline-axis" aria-hidden="true">
        <span className="timeline-axis-label" />
        <span className="timeline-axis-track">
          {[0, 0.25, 0.5, 0.75, 1].map((f) => (
            <span key={f} className="timeline-tick" style={{ left: `${f * 100}%` }}>
              <i>{fmtDur(span * f)}</i>
            </span>
          ))}
        </span>
      </div>
      <ol className="timeline-rows">
        {visible.map((r) => {
          const left = Math.min(Math.max((r.start - t0) / span, 0), 1) * 100;
          const width = Math.max(Math.min((r.end - r.start) / span, 1 - left / 100) * 100, 0.25);
          const call = r.call;
          const flags = call ? flagNames(call) : [];
          const failed = call && !call.wall && (call.stream_error || (call.status_code ?? 200) >= 400);
          const kindClass = r.kind === "root" ? "kind-root" : r.kind === "iteration" ? "kind-turn" : "kind-call";
          const status = call?.wall ? "blocked" : failed ? "error" : "";
          return (
            <li key={r.key} className={`timeline-row ${kindClass} ${status}`}>
              <div className="timeline-line" style={{ ["--depth" as string]: r.depth }}>
                <div className="timeline-label">
                  {r.children > 0 ? (
                    <button type="button" className="timeline-caret" aria-label={collapsed.has(r.key) ? "expand" : "collapse"}
                            aria-expanded={!collapsed.has(r.key)} onClick={() => toggle(r.key)}>
                      {collapsed.has(r.key) ? "▸" : "▾"}
                    </button>
                  ) : <span className="timeline-caret" />}
                  <button type="button" className="timeline-name"
                          onClick={call?.session_id ? () => onOpenSession(call.session_id!) : undefined}
                          title={call
                            ? `${fmtClock(call.timestamp)}${call.tools.length ? ` · ${call.tools.join(", ")}` : ""}${call.session_id ? " · open its trace" : ""}`
                            : r.kind === "iteration" ? `${plural(r.count ?? 0, "call")} in this iteration` : undefined}>
                    {r.kind === "call" ? (
                      <ProviderMark model={call?.model_id} />
                    ) : (
                      <span className={`timeline-glyph ${r.kind === "root" ? "g-root" : "g-turn"}`} aria-hidden="true">
                        {r.kind === "root" ? "◆" : "#"}
                      </span>
                    )}
                    <span className="timeline-text">{r.name}</span>
                    {call?.wall && <span className="badge blocked" title="refused by the ledger's budget wall, not a failure">refused</span>}
                    {failed && <span className="badge error">failed</span>}
                    {flags.length > 0 && <span className="badge flagged" title={flags.join(", ")}>flagged</span>}
                  </button>
                  <span className={`timeline-stat mono${r.cost != null && !call && (r.estimated > 0 || r.unpriced > 0) ? " noted" : ""}`}>
                    {r.tokens > 0 && `${fmtNum(r.tokens)} tok · `}
                    {call ? <button type="button" className="price-link" aria-expanded={pricing === call.action_id}
                      title="Show recorded usage and pricing"
                      onClick={() => setPricing(pricing === call.action_id ? null : call.action_id)}>
                      {fmtUsd(r.cost)}
                    </button> : fmtUsd(r.cost)}
                    {r.cost != null && r.estimated > 0 && (call ? " (estimate)" : ` (${ESTIMATE_LABEL})`)}
                    {r.cost != null && r.unpriced > 0 && ` + ${r.unpriced} unpriced`}
                  </span>
                </div>
                <div className="timeline-track">
                  <span className="timeline-bar" style={{ left: `${left}%`, width: `${width}%` }}
                        title={`${fmtClock(new Date(r.start).toISOString())} · ${fmtDur(r.end - r.start)}`} />
                  <span className="timeline-dur mono" style={{ left: `${Math.min(left + width, 100)}%` }}>{fmtDur(r.end - r.start)}</span>
                </div>
              </div>
              {call && pricing === call.action_id && <PricingEvidence actionId={call.action_id} />}
            </li>
          );
        })}
      </ol>
    </div>
  );
}
