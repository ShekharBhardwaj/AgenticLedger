import { useRef, useState } from "react";
import { createProject, deleteProject, renameProject, setLabel } from "../api";
import { IconPicker, LabelMark, Mark, MarkPlaceholder } from "../LabelMarks";

/** #47 — shared label controls for session and run cards: a ★ pin that
 *  keeps things findable, and a ✎ editor for the human name + project
 *  (and, since marks, an icon and a color).
 *  Ids stay stable underneath; the label is just how humans refer to it. */

type SavedLabel = {
  pinned?: boolean; label?: string | null; project?: string | null;
  icon?: string | null; color?: string | null;
};

export function PinButton({ scope, refId, pinned, onSaved }: {
  scope: "session" | "run"; refId: string; pinned: boolean; onSaved: (patch: SavedLabel) => void;
}) {
  return (
    <button
      className={`card-pin ${pinned ? "on" : ""}`}
      title={pinned ? "Unpin" : "Pin: keeps it at the top of the list"}
      onClick={(e) => {
        e.stopPropagation();
        setLabel(scope, refId, { pinned: !pinned }).then(() => onSaved({ pinned: !pinned })).catch(() => {});
      }}
    >
      {pinned ? "★" : "☆"}
    </button>
  );
}

export function LabelEditor({ scope, refId, label, project, projects, icon, color, onSaved, onClose }: {
  scope: "session" | "run"; refId: string;
  label: string | null; project: string | null;
  projects: string[]; onSaved: (patch: SavedLabel) => void; onClose: () => void;
  icon?: string | null; color?: string | null;
}) {
  // A human-chosen id (agenticledger run <name>, or a caller-set session id)
  // IS the name — start the field there so renaming edits rather than
  // retypes. Machine ids (auto-...) start blank.
  const [name, setName] = useState(label ?? (refId.startsWith("auto-") ? "" : refId));
  const [proj, setProj] = useState(project ?? "");
  // The mark is held here until Save, like the name: closing the picker
  // commits nothing, Cancel drops it. "" tells the server to clear.
  const [mark, setMark] = useState<Mark>({ icon: icon ?? null, color: color ?? null });
  const [picking, setPicking] = useState(false);
  // The picker takes focus when it opens; closing hands it back to this
  // button so a keyboard user keeps their place in the editor.
  const markBtn = useRef<HTMLButtonElement>(null);
  const closePicker = () => { setPicking(false); markBtn.current?.focus(); };
  const marked = Boolean(mark.icon || mark.color);
  const save = () => {
    setLabel(scope, refId, { name, project: proj, icon: mark.icon ?? "", color: mark.color ?? "" })
      .then(() => { onSaved({ label: name || null, project: proj || null, ...mark }); onClose(); })
      .catch(() => {});
  };
  return (
    <div className="label-edit" onClick={(e) => e.stopPropagation()}>
      <div className="mark-row">
        <button type="button" className="mark-btn" ref={markBtn}
                aria-expanded={picking} aria-haspopup="dialog"
                aria-label={marked ? "Change icon" : "Add icon"}
                title={`Pick an icon and a color for this ${scope}`}
                onClick={() => setPicking((p) => !p)}>
          {marked ? <LabelMark icon={mark.icon} color={mark.color} /> : <MarkPlaceholder />}
          <span>{marked ? "Change icon" : "Add icon"}</span>
        </button>
      </div>
      {picking && (
        <IconPicker value={mark} onChange={setMark} onClose={closePicker} />
      )}
      <input
        autoFocus
        placeholder={`name this ${scope}…`}
        value={name}
        onChange={(e) => setName(e.target.value)}
        onKeyDown={(e) => { if (e.key === "Enter") save(); if (e.key === "Escape") onClose(); }}
      />
      <input
        placeholder="project (optional)"
        list="al-projects"
        value={proj}
        onChange={(e) => setProj(e.target.value)}
        onKeyDown={(e) => { if (e.key === "Enter") save(); if (e.key === "Escape") onClose(); }}
      />
      <datalist id="al-projects">
        {projects.map((p) => <option key={p} value={p} />)}
      </datalist>
      <div className="key-actions">
        <button className="link-btn" onClick={save}>Save</button>
        <button className="link-btn" onClick={onClose}>Cancel</button>
      </div>
    </div>
  );
}

export const STARRED = "__starred__";
// Dropdown values for run-based groups: a session nobody filed still
// belongs to its run, so the run acts as its default project.
export const RUN_PREFIX = "run:";

/** Filter dropdown (two built-in views, then the user's projects) plus a
 *  "+ project" creator: name it now, optionally bind it to an app id so
 *  matching work — past and future — files itself. */
export function ProjectFilter({ projects, value, onChange, hasPinned, knownApps, onCreated, sessionCount, runGroups }: {
  projects: string[]; value: string; onChange: (v: string) => void;
  hasPinned?: boolean; knownApps?: string[]; onCreated?: (rebound?: boolean) => void;
  sessionCount?: number;   // how many items the current project filter shows
  runGroups?: string[];    // run ids acting as default projects for unfiled work
}) {
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState("");
  const [appId, setAppId] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [managing, setManaging] = useState<"rename" | "delete" | null>(null);
  const [newName, setNewName] = useState("");
  const [confirmText, setConfirmText] = useState("");
  const isProject = value !== "" && value !== STARRED && !value.startsWith(RUN_PREFIX);

  const doRename = () => {
    renameProject(value, newName.trim())
      .then(() => { setManaging(null); onChange(newName.trim()); onCreated?.(); })
      .catch((e) => setError(e.message));
  };
  const doDelete = (purge: boolean) => {
    deleteProject(value, purge)
      .then(() => { setManaging(null); onChange(""); onCreated?.(); })
      .catch((e) => setError(e.message));
  };

  const save = () => {
    createProject(name.trim(), appId.trim() || undefined)
      .then(() => {
        setCreating(false); setName(""); setAppId(""); setError(null);
        onCreated?.(!!appId.trim());
      })
      .catch((e) => setError(e.message));
  };

  return (
    <div className="project-filter-row">
      {(value || projects.length > 0 || hasPinned || (runGroups?.length ?? 0) > 0) && (
        <select
          className="project-filter"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          title="Narrow the list: everything, everything starred, or one project"
        >
          <option value="">all projects</option>
          <option value={STARRED}>★ all starred</option>
          {projects.map((p) => <option key={p} value={p}>{p}</option>)}
          {value.startsWith(RUN_PREFIX) && !runGroups?.includes(value.slice(RUN_PREFIX.length)) &&
            <option value={value}>{value.slice(RUN_PREFIX.length)}</option>}
          {(runGroups?.length ?? 0) > 0 && (
            <optgroup label="runs (unfiled work groups under its run)">
              {runGroups!.map((r) => (
                <option key={r} value={`${RUN_PREFIX}${r}`}>{r}</option>
              ))}
            </optgroup>
          )}
        </select>
      )}
      {isProject && !creating && !managing && (
        <>
          <button className="link-btn" style={{ marginTop: 0 }} title="Rename this project everywhere"
                  onClick={() => { setNewName(value); setManaging("rename"); setError(null); }}>
            ✎
          </button>
          <button className="link-btn project-delete" style={{ marginTop: 0 }}
                  title="Delete this project"
                  onClick={() => { setManaging("delete"); setError(null); setConfirmText(""); }}>
            🗑
          </button>
        </>
      )}
      {managing === "rename" && (
        <div className="label-edit" style={{ width: "100%" }}>
          <input autoFocus value={newName} onChange={(e) => setNewName(e.target.value)}
                 onKeyDown={(e) => { if (e.key === "Enter" && newName.trim()) doRename();
                                     if (e.key === "Escape") setManaging(null); }} />
          {error && <div className="key-status warn">{error}</div>}
          <div className="key-actions">
            <button className="link-btn" disabled={!newName.trim()} onClick={doRename}>Rename</button>
            <button className="link-btn" onClick={() => setManaging(null)}>Cancel</button>
          </div>
        </div>
      )}
      {managing === "delete" && (
        <div className="label-edit" style={{ width: "100%" }}>
          <div className="muted" style={{ fontSize: 12.5 }}>
            Delete “{value}”? Two very different things:
          </div>
          <button className="link-btn" onClick={() => doDelete(false)}>
            remove project; its {sessionCount ?? ""} sessions survive, unfiled
          </button>
          <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
            …or destroy everything under it. Type <b>{value}</b> to unlock:
          </div>
          <input
            placeholder={`type “${value}” to confirm`}
            value={confirmText}
            onChange={(e) => setConfirmText(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Escape") setManaging(null); }}
          />
          <button className="link-btn project-purge"
                  disabled={confirmText !== value}
                  onClick={() => doDelete(true)}>
            ⚠ permanently delete project AND its {sessionCount ?? ""} sessions, calls and all
          </button>
          {error && <div className="key-status warn">{error}</div>}
          <div className="key-actions">
            <button className="link-btn"
                    onClick={() => { setManaging(null); setConfirmText(""); }}>
              Cancel
            </button>
          </div>
        </div>
      )}
      {!creating ? (
        <button className="link-btn project-new" style={{ marginTop: 0 }}
                title="Create a project, optionally bound to an app id so its sessions file themselves"
                onClick={() => setCreating(true)}>
          + project
        </button>
      ) : (
        <div className="label-edit" style={{ width: "100%" }}>
          <input autoFocus placeholder="project name…" value={name}
                 onChange={(e) => setName(e.target.value)}
                 onKeyDown={(e) => { if (e.key === "Enter" && name.trim()) save();
                                     if (e.key === "Escape") setCreating(false); }} />
          <input placeholder="auto-file app id (optional)" value={appId}
                 list="al-known-apps"
                 title="Sessions and runs carrying this app id file themselves under the project, including ones already captured"
                 onChange={(e) => setAppId(e.target.value)}
                 onKeyDown={(e) => { if (e.key === "Enter" && name.trim()) save();
                                     if (e.key === "Escape") setCreating(false); }} />
          <datalist id="al-known-apps">
            {(knownApps ?? []).map((a) => <option key={a} value={a} />)}
          </datalist>
          {error && <div className="key-status warn">{error}</div>}
          <div className="key-actions">
            <button className="link-btn" disabled={!name.trim()} onClick={save}>Create</button>
            <button className="link-btn" onClick={() => setCreating(false)}>Cancel</button>
          </div>
        </div>
      )}
    </div>
  );
}

/** Does a row belong in the current filter view? */
export function matchesFilter<T extends { pinned: boolean; project: string | null; run_id?: string | null }>(
  row: T, filter: string,
): boolean {
  if (!filter) return true;
  if (filter === STARRED) return row.pinned;
  if (filter.startsWith(RUN_PREFIX)) return row.run_id === filter.slice(RUN_PREFIX.length);
  return row.project === filter;
}

/** Pinned first, otherwise keep the incoming (recency) order. */
export function pinnedFirst<T extends { pinned: boolean }>(rows: T[]): T[] {
  return [...rows].sort((a, b) => Number(b.pinned) - Number(a.pinned));
}

/** #87 — the sidebar's clock direction. Newest first is the default;
 *  the toggle flips to oldest first. Pinned rows still float to the top
 *  in either direction (apply pinnedFirst AFTER this). */
export function timeSorted<T extends { last_call_at?: string | null; started_at?: string | null }>(
  rows: T[], oldestFirst: boolean,
): T[] {
  const when = (r: T) => r.last_call_at ?? r.started_at ?? "";
  return [...rows].sort((a, b) =>
    when(a).localeCompare(when(b)) * (oldestFirst ? 1 : -1));
}

export function TimeSortToggle({ oldestFirst, onChange }: {
  oldestFirst: boolean; onChange: (v: boolean) => void;
}) {
  return (
    <div className="sort-row">
      <button className="sort-toggle"
              title={oldestFirst
                ? "oldest first — click for newest first"
                : "newest first — click for oldest first"}
              onClick={() => onChange(!oldestFirst)}>
        {oldestFirst ? "↑ old" : "↓ new"}
      </button>
    </div>
  );
}
