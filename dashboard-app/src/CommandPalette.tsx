import { useEffect, useMemo, useRef, useState } from "react";
import { Call, fmtUsd, get, getPage, listQuery, plural, Run, Session } from "./api";
import ProviderMark from "./views/ProviderMark";

/** One bar over everything the ledger knows. Cmd+K (Ctrl+K) opens it;
 *  typing narrows runs, traces and agents instantly from the lists the
 *  ledger already serves, and any free text of three or more characters
 *  also searches inside the recorded calls themselves. field:value
 *  tokens narrow one field: agent:barcode model:sonnet run:find
 *  project:demo trace:s1. Everything else is matched as plain text.
 *  Enter jumps to the selected row. The palette reads, never writes. */

type Item =
  | { kind: "page"; label: string; tab: string }
  | { kind: "run"; run: Run }
  | { kind: "trace"; session: Session }
  | { kind: "agent"; name: string; traces: number }
  | { kind: "call"; call: Call };

const PAGES: Array<{ label: string; tab: string }> = [
  { label: "Runs", tab: "runs" },
  { label: "Traces", tab: "sessions" },
  { label: "Reports", tab: "reports" },
  { label: "Settings", tab: "settings" },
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

// Opening the palette only needs recent rows. Once the user searches,
// follow the API's total, sharing the pages across keystrokes. New calls
// can shift the page boundaries, so keep just one row per id.
function useHistory<T extends Run | Session>(path: string, searching: boolean) {
  const [rows, setRows] = useState<T[]>([]);
  const [offset, setOffset] = useState<number | null>(0);
  const [failed, setFailed] = useState(false);
  const pending = offset !== null && (offset === 0 || searching);
  useEffect(() => {
    if (!pending || offset === null || failed) return;
    const controller = new AbortController();
    const url = path + listQuery(offset === 0 ? 50 : 500, "", `&offset=${offset}`);
    getPage<T>(url, controller.signal).then(({ items, total }) => {
      if (controller.signal.aborted) return;
      setRows((prev) => {
        const all = new Map<string, T>();
        for (const row of [...prev, ...items]) {
          all.set("session_id" in row ? row.session_id : row.run_id, row);
        }
        return [...all.values()];
      });
      const next = offset + items.length;
      setOffset(items.length > 0 && next < total ? next : null);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [path, offset, pending, failed]);
  return { rows, pending: pending && !failed, failed };
}

export default function CommandPalette({ onClose, onGoTab, onOpenRun, onOpenTrace, onOpenCall }: {
  onClose: () => void;
  onGoTab: (tab: string) => void;
  onOpenRun: (runId: string) => void;
  onOpenTrace: (sessionId: string) => void;
  onOpenCall: (sessionId: string, actionId: string) => void;
}) {
  const [raw, setRaw] = useState("");
  const runs = useHistory<Run>("/api/runs", !!raw.trim());
  const sessions = useHistory<Session>("/api/sessions", !!raw.trim());
  const [calls, setCalls] = useState<Call[]>([]);
  const [callPending, setCallPending] = useState(false);
  const [callFailed, setCallFailed] = useState(false);
  const searching = runs.pending || sessions.pending || callPending;
  const incomplete = runs.failed || sessions.failed || callFailed;
  const [cursor, setCursor] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const query = useMemo(() => parseQuery(raw), [raw]);

  // The server applies every field to the matching calls before limiting
  // the result. A filter change invalidates the previous request too.
  useEffect(() => {
    setCalls([]);
    setCallFailed(false);
    setCallPending(query.text.length >= 3);
    if (query.text.length < 3) return;
    const controller = new AbortController();
    const t = window.setTimeout(() => {
      const params = new URLSearchParams({ q: query.text, ...query.fields });
      get<Call[]>(`/api/search?${params}`, controller.signal)
        .then((v) => { if (!controller.signal.aborted) setCalls(v.slice(0, 8)); })
        .catch(() => { if (!controller.signal.aborted) setCallFailed(true); })
        .finally(() => { if (!controller.signal.aborted) setCallPending(false); });
    }, 250);
    return () => { window.clearTimeout(t); controller.abort(); };
  }, [query]);

  const items = useMemo<Item[]>(() => {
    const { text, fields } = query;
    const out: Item[] = [];

    const runOk = (r: Run) =>
      (!fields.run || has(r.run_id, fields.run) || has(r.label, fields.run)) &&
      (!fields.project || has(r.project, fields.project)) &&
      (!fields.model || has(r.models, fields.model)) &&
      !fields.agent && !fields.trace && !fields.session &&
      (!text || has(r.run_id, text) || has(r.label, text) || has(r.project, text));
    const traceOk = (s: Session) =>
      (!fields.trace || has(s.session_id, fields.trace) || has(s.label, fields.trace)) &&
      (!fields.session || has(s.session_id, fields.session) || has(s.label, fields.session)) &&
      (!fields.agent || has(s.agent_name, fields.agent)) &&
      (!fields.model || has(s.model_id, fields.model)) &&
      (!fields.run || has(s.run_id, fields.run)) &&
      (!fields.project || has(s.project, fields.project)) &&
      (!text || has(s.session_id, text) || has(s.label, text) ||
        has(s.agent_name, text) || has(s.run_id, text));

    if (!raw.trim()) {
      out.push(...PAGES.map((p) => ({ kind: "page", ...p }) as Item));
      out.push(...runs.rows.slice(0, 4).map((run) => ({ kind: "run", run }) as Item));
      out.push(...sessions.rows.slice(0, 4).map((session) => ({ kind: "trace", session }) as Item));
      return out;
    }
    out.push(...PAGES.filter((p) => !Object.keys(query.fields).length &&
      has(p.label, text) && text).map((p) => ({ kind: "page", ...p }) as Item));
    out.push(...runs.rows.filter(runOk).slice(0, 6).map((run) => ({ kind: "run", run }) as Item));
    const matched = sessions.rows.filter(traceOk);
    out.push(...matched.slice(0, 6).map((session) => ({ kind: "trace", session }) as Item));

    // Agents the matching traces belong to, as a one-click narrowing.
    const byAgent = new Map<string, number>();
    for (const s of matched) if (s.agent_name) byAgent.set(s.agent_name, (byAgent.get(s.agent_name) ?? 0) + 1);
    if (!query.fields.agent) {
      out.push(...[...byAgent.entries()]
        .slice(0, 4)
        .map(([name, traces]) => ({ kind: "agent", name, traces }) as Item));
    }
    out.push(...calls.map((call) => ({ kind: "call", call }) as Item));
    return out;
  }, [query, raw, runs.rows, sessions.rows, calls]);

  useEffect(() => { setCursor(0); }, [raw, items.length]);

  const jump = (item: Item) => {
    if (item.kind === "agent") { setRaw(`agent:${item.name} `); inputRef.current?.focus(); return; }
    if (item.kind === "page") onGoTab(item.tab);
    if (item.kind === "run") onOpenRun(item.run.run_id);
    if (item.kind === "trace") onOpenTrace(item.session.session_id);
    if (item.kind === "call" && item.call.session_id) onOpenCall(item.call.session_id, item.call.action_id);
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
      : it.kind === "trace" ? "Traces" : it.kind === "agent" ? "Agents" : "Inside the calls";
    const cur = label(items[i]);
    return i === 0 || label(items[i - 1]) !== cur ? cur : null;
  };

  return (
    <div className="palette-overlay" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="palette" role="dialog" aria-label="Search the ledger">
        <div className="palette-input-row">
          <input ref={inputRef} className="palette-input" value={raw} spellCheck={false} autoFocus
                 placeholder="Search runs, traces, agents, and inside every call…"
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
                  <span className="palette-meta mono">{fmtUsd(item.session.total_cost_usd)}</span>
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
              </button>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
