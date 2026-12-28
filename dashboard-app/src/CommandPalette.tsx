import { savingsUrl, settingsTopics } from "./navigation";
import { costLabel } from "./cost";
import { useEffect, useMemo, useRef, useState } from "react";
import { AgentMatch, Call, GatewayCall, get, getPage, plural, Run, Session } from "./api";
import ProviderMark from "./views/ProviderMark";

/** One bar over everything the ledger knows. Cmd+K (Ctrl+K) opens it;
 *  the server filters metadata before applying the result limit.
 *  Any free text of three or more characters
 *  also searches inside the recorded calls themselves. field:value
 *  tokens narrow one field: agent:barcode model:sonnet run:find
 *  project:demo trace:s1. Everything else is matched as plain text.
 *  Enter jumps to the selected row. The palette reads, never writes. */

type Item =
  | { kind: "page"; label: string; tab: string }
  | { kind: "run"; run: Run }
  | { kind: "trace"; session: Session }
  | { kind: "agent"; name: string; traces: number }
  | { kind: "call"; call: Call }
  | { kind: "gateway"; record: GatewayCall };

const PAGES: Array<{ label: string; tab: string; keywords?: string }> = [
  { label: "Runs", tab: "runs" },
  { label: "Traces", tab: "sessions" },
  { label: "Evaluations", tab: "evaluations", keywords: "datasets replay compare models" },
  { label: "Savings", tab: savingsUrl, keywords: "cost optimization" },
  { label: "Reports", tab: "reports" },
  { label: "Gateway", tab: "gateway", keywords: "routing routes fallback load balancing providers models team keys traffic policy rollback" },
  { label: "Overview", tab: "overview", keywords: "managed chat provider tests trials failover demo" },
  { label: "Security", tab: "security", keywords: "guardrails incidents simulate masking injection" },
  { label: "Dashboard guide", tab: "guide", keywords: "help getting started" },
  ...settingsTopics.filter(topic => topic.href !== "#/gateway").map(topic => ({
    label: topic.path ? "Settings · " + topic.name : "Settings",
    tab: topic.href, keywords: topic.hint,
  })),
];

const FIELDS = ["agent", "model", "run", "project", "trace", "session"] as const;
type Field = (typeof FIELDS)[number];

interface Query { text: string; fields: Partial<Record<Field, string>>; }

function parseQuery(raw: string): Query {
  const fields: Partial<Record<Field, string>> = {};
  const rest: string[] = [];
  for (const word of raw.trim().split(/\s+/).filter(Boolean)) {
    const m = word.match(/^(\w+):(.*)$/);
    const field = m && (FIELDS as readonly string[]).includes(m[1].toLowerCase())
      ? (m[1].toLowerCase() as Field) : null;
    if (field && m![2]) fields[field] = m![2].toLowerCase();
    else rest.push(word.toLowerCase());
  }
  return { text: rest.join(" "), fields };
}

const has = (hay: unknown, needle: string) =>
  String(hay ?? "").toLowerCase().includes(needle);

// Message bodies arrive as parsed JSON (lists of role and content
// parts), so the readable text is gathered from every string inside.
function textOf(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(textOf).join(" ");
  if (value && typeof value === "object") return Object.values(value).map(textOf).join(" ");
  return "";
}

function snippet(call: Call, text: string): string {
  let fallback = "";
  for (const value of [call.content, call.messages, call.system_prompt, call.agent_name, call.user_id]) {
    const flat = textOf(value).replace(/\s+/g, " ");
    if (!fallback) fallback = flat.slice(0, 90);
    const at = flat.toLowerCase().indexOf(text);
    if (at >= 0) return (at > 30 ? "…" : "") + flat.slice(Math.max(0, at - 30), at + 60);
  }
  return fallback;
}

// Match against the full ledger without walking its history from the browser.
// Keep metadata independent of the slower search inside captured calls.
function useMatches(query: Query) {
  const [runs, setRuns] = useState<Run[]>([]);
  const [sessions, setSessions] = useState<Session[]>([]);
  const [agents, setAgents] = useState<AgentMatch[]>([]);
  const [calls, setCalls] = useState<Call[]>([]);
  const [records, setRecords] = useState<GatewayCall[]>([]);
  const [searching, setSearching] = useState(true);
  const [incomplete, setIncomplete] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const { text, fields } = query;
    const filtered = !!text || Object.keys(fields).length > 0;
    setRuns([]); setSessions([]); setAgents([]); setCalls([]); setRecords([]);
    setSearching(true); setIncomplete(false);
    const t = window.setTimeout(() => {
      const params = new URLSearchParams({ limit: filtered ? "6" : "4", ...fields });
      if (filtered) params.set("palette", "1");
      if (text) params.set("q", text);
      const requests = [
        getPage<Session>(`/api/sessions?${params}`, signal).then(({ items, agents }) => {
          if (signal.aborted) return;
          setSessions(items.slice(0, 6));
          if (filtered && !fields.agent) setAgents(agents.slice(0, 4));
        }),
      ];
      if (!fields.agent && !fields.trace && !fields.session) {
        requests.push(getPage<Run>(`/api/runs?${params}`, signal).then(({ items }) => {
          if (!signal.aborted) setRuns(items.slice(0, 6));
        }));
      }
      if (text.length >= 3) {
        const search = new URLSearchParams({ q: text, limit: "8", ...fields });
        requests.push(get<Call[]>(`/api/search?${search}`, signal).then((matches) => {
          if (!signal.aborted) setCalls(matches.slice(0, 8));
        }));
        // What agents sent through the tool gateway. A record opens its trace,
        // so one that names no session has nowhere to go and is left out.
        if (!Object.keys(fields).length) {
          const gateway = new URLSearchParams({ q: text, limit: "8" });
          requests.push(get<GatewayCall[]>(`/api/gateway-calls?${gateway}`, signal).then((matches) => {
            if (!signal.aborted) setRecords(matches.filter((m) => m.session_id).slice(0, 6));
          }));
        }
      }
      Promise.allSettled(requests).then((results) => {
        if (signal.aborted) return;
        setSearching(false);
        setIncomplete(results.some((r) => r.status === "rejected"));
      });
    }, filtered ? 220 : 0);
    return () => { window.clearTimeout(t); controller.abort(); };
  }, [query]);
  return { runs, sessions, agents, calls, records, searching, incomplete };
}

export default function CommandPalette({ onClose, onGoTab, onOpenRun, onOpenTrace, onOpenCall }: {
  onClose: () => void;
  onGoTab: (tab: string) => void;
  onOpenRun: (runId: string) => void;
  onOpenTrace: (sessionId: string) => void;
  onOpenCall: (sessionId: string, actionId: string) => void;
}) {
  const [raw, setRaw] = useState("");
  const [cursor, setCursor] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const query = useMemo(() => parseQuery(raw), [raw]);

  const { runs, sessions, agents, calls, records, searching, incomplete } = useMatches(query);

  const items = useMemo<Item[]>(() => {
    const out: Item[] = [];
    if (!Object.keys(query.fields).length) {
      for (const page of PAGES) {
        if (query.text ? has(page.label, query.text) || has(page.keywords, query.text) : !page.tab.startsWith("#/settings/")) {
          out.push({ kind: "page", ...page });
        }
      }
    }
    for (const run of runs) out.push({ kind: "run", run });
    for (const session of sessions) out.push({ kind: "trace", session });
    for (const agent of agents) out.push({ kind: "agent", ...agent });
    for (const call of calls) out.push({ kind: "call", call });
    for (const record of records) out.push({ kind: "gateway", record });
    return out;
  }, [query, runs, sessions, agents, calls, records]);

  useEffect(() => { setCursor(0); }, [raw, items.length]);

  const jump = (item: Item) => {
    if (item.kind === "agent") { setRaw(`agent:${item.name} `); inputRef.current?.focus(); return; }
    if (item.kind === "page") onGoTab(item.tab);
    if (item.kind === "run") onOpenRun(item.run.run_id);
    if (item.kind === "trace") onOpenTrace(item.session.session_id);
    if (item.kind === "call" && item.call.session_id) onOpenCall(item.call.session_id, item.call.action_id);
    if (item.kind === "gateway" && item.record.session_id) onOpenTrace(item.record.session_id);
    onClose();
  };

  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") { e.preventDefault(); onClose(); }
    if (e.key === "ArrowDown") { e.preventDefault(); setCursor((c) => Math.min(c + 1, items.length - 1)); }
    if (e.key === "ArrowUp") { e.preventDefault(); setCursor((c) => Math.max(c - 1, 0)); }
    if (e.key === "Enter" && items[cursor]) { e.preventDefault(); jump(items[cursor]); }
    window.requestAnimationFrame(() =>
      listRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" }));
  };

  const group = (i: number): string | null => {
    const label = (it: Item) => it.kind === "page" ? "Pages" : it.kind === "run" ? "Runs"
      : it.kind === "trace" ? "Traces" : it.kind === "agent" ? "Agents"
      : it.kind === "gateway" ? "Through the tool gateway" : "Inside the calls";
    const cur = label(items[i]);
    return i === 0 || label(items[i - 1]) !== cur ? cur : null;
  };

  return (
    <div className="palette-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="palette" role="dialog" aria-label="Search the ledger">
        <div className="palette-input-row">
          <input ref={inputRef} className="palette-input" value={raw} spellCheck={false} autoFocus
                 placeholder="Search runs, traces, agents, tool calls, and inside every call…"
                 aria-label="Search the ledger"
                 onChange={(e) => setRaw(e.target.value)} onKeyDown={onKey} />
          {searching && <span className="muted palette-wait">searching…</span>}
        </div>
        <div className="palette-hint muted">
          agent: model: run: project: trace: narrow a field · plain text reaches message bodies · Esc closes
        </div>
        <div className="palette-list" ref={listRef} role="listbox">
          {incomplete && <div role="status" className="palette-hint">Some results could not be loaded.</div>}
          {items.length === 0 && !incomplete && (
            <div className="empty palette-empty">
              {searching ? "Searching…" : "No matches."}
            </div>
          )}
          {items.map((item, i) => (
            <div key={i}>
              {group(i) && <div className="palette-group muted">{group(i)}</div>}
              <button type="button" role="option" aria-selected={i === cursor}
                      className={`palette-item ${i === cursor ? "active" : ""}`}
                      onMouseEnter={() => setCursor(i)} onClick={() => jump(item)}>
                {item.kind === "page" && <><span className="palette-kind">↪</span>{item.label}</>}
                {item.kind === "run" && <>
                  <span className="palette-kind">▶</span>
                  <span className="palette-text">{item.run.label || item.run.run_id}</span>
                  <span className="palette-meta mono">{plural(item.run.call_count, "call")}</span>
                </>}
                {item.kind === "trace" && <>
                  <span className="palette-kind">≡</span>
                  <span className="palette-text">{item.session.label || item.session.session_id}</span>
                  {item.session.agent_name && <span className="badge fw">{item.session.agent_name}</span>}
                  <span className="palette-meta mono">{costLabel(item.session)}</span>
                </>}
                {item.kind === "agent" && <>
                  <span className="palette-kind">A</span>
                  <span className="palette-text">{item.name}</span>
                  <span className="palette-meta mono">{plural(item.traces, "trace")}</span>
                </>}
                {item.kind === "call" && <>
                  <ProviderMark model={item.call.model_id} />
                  <span className="palette-text">{snippet(item.call, query.text)}</span>
                  <span className="palette-meta mono">{item.call.session_id?.slice(0, 12)}</span>
                </>}
                {item.kind === "gateway" && <>
                  <span className="palette-kind">⚒</span>
                  <span className="palette-text">
                    {item.record.tool ? `${item.record.server}/${item.record.tool}` : `${item.record.server} ${item.record.kind}`}
                    {" · "}{item.record.agent}
                  </span>
                  {item.record.outcome !== "delivered" && <span className="badge blocked">{item.record.outcome.split("_").join(" ")}</span>}
                  <span className="palette-meta mono">{item.record.session_id?.slice(0, 12)}</span>
                </>}
              </button>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
