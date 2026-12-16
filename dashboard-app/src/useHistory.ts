import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { getPage, listProjects, listQuery, LiveCall, liveUpdates, Position, Run, Session } from "./api";

const PAGE = 50;
type Row = Run | Session;
const id = (row: Row) => "session_id" in row ? row.session_id : row.run_id;

interface History<T> {
  rows: T[];
  total: number | null;
  next: Position | null;
  extended: boolean;
  error: string | null;
}

function empty<T>(): History<T> {
  return { rows: [], total: null, next: null, extended: false, error: null };
}

/** One request at a time per sidebar. A burst during a fetch schedules
 *  just one trailing refresh. Switching projects cancels the old page. */
export function useHistory<T extends Row>(path: string, project: string) {
  const [history, setHistory] = useState<History<T>>(empty);
  const [loading, setLoading] = useState(false);
  const [projects, setProjects] = useState<string[]>([]);
  const current = useRef(history);
  const pending = useRef<AbortController | null>(null);
  const queued = useRef(false);
  const commit = useCallback((next: History<T>) => {
    current.current = next;
    setHistory(next);
  }, []);

  const load = useCallback(async function read(append: boolean): Promise<T[]> {
    if (pending.current) {
      if (!append) queued.current = true;
      return [];
    }
    const position = append ? current.current.next : null;
    if (append && !position) return [];
    const controller = new AbortController();
    pending.current = controller;
    setLoading(true);
    try {
      const page = await getPage<T>(path + listQuery(PAGE, project, position), controller.signal);
      if (controller.signal.aborted) return [];
      const before = current.current;
      const seen = new Set(before.rows.map(id));
      const added = page.items.filter((row) => !seen.has(id(row)));

      // A head refresh must not rewind a user's older-page cursor. Rebase
      // when the dataset shrank or a whole unseen page arrived in one burst,
      // otherwise preserving the tail would leave a gap or show deleted rows.
      const keepTail = before.extended && page.total >= (before.total ?? 0)
        && added.length < page.items.length;
      const merged = new Map<string, T>();
      const first = append ? before.rows : page.items;
      const second = append ? page.items : keepTail ? before.rows : [];
      for (const row of first) merged.set(id(row), row);
      for (const row of second) if (!merged.has(id(row))) merged.set(id(row), row);
      const rows = [...merged.values()];
      let next = page.next;
      if (!append && keepTail) {
        next = before.next && "offset" in before.next ? { offset: rows.length } : before.next;
      }
      if (!page.items.length || rows.length >= page.total ||
          (position && next && "cursor" in position && "cursor" in next && next.cursor === position.cursor) ||
          (position && next && "offset" in position && "offset" in next && next.offset <= position.offset)) {
        next = null;
      }
      commit({ rows, total: page.total, next, extended: append || keepTail, error: null });
      return added;
    } catch (error) {
      if (!controller.signal.aborted) {
        commit({ ...current.current, error: error instanceof Error ? error.message : String(error) });
      }
      return [];
    } finally {
      if (!controller.signal.aborted) {
        pending.current = null;
        setLoading(false);
        if (queued.current) {
          queued.current = false;
          void read(false);
        }
      }
    }
  }, [path, project, commit]);

  useEffect(() => {
    commit(empty());
    void load(false);
    return () => {
      pending.current?.abort();
      pending.current = null;
      queued.current = false;
    };
  }, [load, commit]);

  // Projects change on edits, not on each arriving call. Include projects
  // observed in live rows even when created in another browser.
  const refreshProjects = useCallback(() => {
    listProjects().then((r) => setProjects(r.projects)).catch(() => {});
  }, []);
  useEffect(refreshProjects, [refreshProjects]);
  const knownProjects = useMemo(() => [...new Set([
    ...projects, ...history.rows.flatMap((row) => row.project ? [row.project] : []),
  ])], [projects, history.rows]);

  const refresh = useCallback(() => { void load(false); }, [load]);
  const reloadProjects = (rebound?: boolean) => {
    refreshProjects();
    if (rebound) {
      // An app binding can change filing on every page.
      pending.current?.abort();
      pending.current = null;
      queued.current = false;
      commit(empty());
      refresh();
    }
  };
  const loadOlder = useCallback(() => load(true), [load]);
  const update = useCallback((key: string, patch: Partial<T>) => {
    const state = current.current;
    commit({ ...state, rows: state.rows.map((r) => id(r) === key ? { ...r, ...patch } : r) });
  }, [commit]);

  return {
    ...history, refresh, loadOlder, loading, update, projects: knownProjects, refreshProjects, reloadProjects,
    older: history.next ? Math.max(0, (history.total ?? 0) - history.rows.length) : 0,
  };
}

/** Fetch details once on selection, then only for that selection's events
 *  or a periodic sync. Coalesce slow reads so a steady stream can neither
 *  pile up requests nor continuously cancel the previous response. */
export function useLiveDetail(
  selected: string | null,
  refresh: () => void,
  read: (key: string | null, signal: AbortSignal, initial: boolean) => Promise<void>,
  onRunCall?: (call: LiveCall) => void,
) {
  const refreshRef = useRef(refresh);
  useEffect(() => { refreshRef.current = refresh; }, [refresh]);
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    let queued = false;
    let changed = false;
    const load = async (initial: boolean) => {
      if (pending) { queued = true; return; }
      pending = true;
      do {
        queued = false;
        await read(selected, controller.signal, initial);
        initial = false;
      } while (queued && !controller.signal.aborted);
      pending = false;
    };
    void load(true);
    const stop = liveUpdates((sync) => {
      refreshRef.current();
      if (selected && (changed || sync)) void load(false);
      changed = false;
    }, (ev) => {
      if (!selected) return;
      if (onRunCall) {
        if (ev.type !== "call" || ev.run_id !== selected) return;
        onRunCall(ev);
      } else if (ev.session_id !== selected) return;
      changed = true;
    });
    return () => { controller.abort(); stop(); };
  }, [selected, read, onRunCall]);
}
