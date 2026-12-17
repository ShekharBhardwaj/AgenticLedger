import { useEffect, useState } from "react";
import { Call, del, get, getCall, post, put } from "../api";
import { Catalog, Dataset, datasets, eligible, Example, promptText, Revision } from "../datasets";
import { ThresholdFields, ThresholdSummary, thresholdValues } from "./Thresholds";
import { savingsUrl } from "../navigation";
import Opportunities from "./Opportunities";
import BatchReplay from "./BatchReplay";
import "./datasets.css";

const home = "#/evaluations";
const path = (d: { dataset_id: string }) => datasets + "/" + d.dataset_id;
const link = (d: { dataset_id: string }) => home + "?id=" + d.dataset_id;
const when = (seconds: number) => new Date(seconds * 1000).toLocaleString();
const split = (text: string) => text.split(",").map(t => t.trim()).filter(Boolean);
const urlFor = (trace: string) => "#/traces/" + encodeURIComponent(trace);

function snapshot(data: Dataset, cases: unknown[] = data.cases) {
  const { name, tags, version } = data;
  return { name, tags, version, cases, thresholds: data.thresholds };
}

function useOperation() {
  const [error, fail] = useState("");
  const [busy, setBusy] = useState(false);
  async function run(fn: () => Promise<void>) {
    setBusy(true);
    fail("");
    try { await fn(); }
    catch (e) { fail(e instanceof Error ? e.message : "Could not finish this operation."); }
    finally { setBusy(false); }
  }
  return { run, busy, alert: error && <p className="replay-error" role="alert">{error}</p> };
}

function Library({ catalog }: { catalog: Catalog }) {
  const { run, busy, alert } = useOperation();
  const [filter, setFilter] = useState("");
  const rows = catalog.datasets.filter(d => [d.name, d.project, ...d.tags].join(" ").toLowerCase().includes(filter.toLowerCase()));
  return <>
    <div className="compare-title">
      <h2>Evaluation datasets</h2>
      {catalog.can_edit && <a className="compare-primary" href={home + "?new=1"}>New dataset</a>}
    </div>
    <a href={savingsUrl}>Cost optimization →</a>
    <p>A dataset groups examples with answers you can check. Compare models on the same questions before switching.</p>
    <details className="dataset-help">
      <summary>How do I test a model?</summary>
      <ol>
        <li>Open <a href="#/traces">Traces</a>, select a conversation and choose <b>Add to dataset</b>.</li>
        <li>Check the expected answer against a trusted source, such as an order record. Verify each case.</li>
        <li>Choose <b>Replay dataset</b> and review the cost before sending any requests. Inspect failed cases before considering savings.</li>
      </ol>
      <a href="#/guide">Dashboard guide →</a>
    </details>
    {catalog.datasets.length > 0 ? <>
      <input type="search" aria-label="Find datasets" placeholder="Find a name, project or tag" value={filter} onChange={e => setFilter(e.target.value)} />
      {rows.map(d => <a className="dataset-row" key={d.dataset_id} href={link(d)}>
        <div><strong>{d.name}</strong> · v{d.version}<small>{[d.project || "Unfiled", ...d.tags].join(" · ")}</small></div>
        <div>{d.verified_count} of {d.case_count} verified<small>{d.original_count > d.case_count ? "Missing source calls" : when(d.created_at)}</small></div>
      </a>)}
      {!rows.length && <p>No matching datasets. <button className="link-btn" onClick={() => setFilter("")}>Clear search</button></p>}
    </> : <section className="dataset-card">
      <h3>Start with a real customer question</h3>
      <p>Open a trace and choose <b>Add to dataset</b>. For a return request, check the order date and policy before marking the expected answer as verified.</p>
      <a href="#/traces">Browse traces →</a>
    </section>}
    {catalog.can_edit ? <details>
      <summary>Import a dataset</summary>
      <p>Choose a dataset JSON file up to 4 MiB. Linked calls must exist here. Imported cases start unverified.</p>
      <input type="file" aria-label="Dataset file" accept=".json,application/json" disabled={busy} onChange={e => {
        const file = e.target.files?.[0];
        e.target.value = "";
        if (file) void run(async () => {
          if (file.size > 4194304) throw new Error("Choose a file up to 4 MiB.");
          const d = await post<Revision>(datasets + "/import", JSON.parse(await file.text()));
          location.hash = link(d);
        });
      }} />
      {alert}
    </details> : <p>Editing requires editor access and full capture.</p>}
  </>;
}

function AddCases({ catalog, trace, calls }: { catalog: Catalog; trace: string; calls: Call[] }) {
  const [target, setTarget] = useState("");
  const [chosen, setChosen] = useState(new Set(calls.length === 1 ? [calls[0].action_id] : []));
  const { run, busy, alert } = useOperation();
  if (!catalog.can_edit) return <p>Editing requires editor access and full capture.</p>;
  if (trace && !calls.length) return <p>This trace has no replayable original calls. <a href="#/traces">Choose another trace</a></p>;
  return <form onSubmit={e => {
    e.preventDefault();
    const data = new FormData(e.currentTarget);
    void run(async () => {
      const current = target ? await get<Dataset>(datasets + "/" + target) : null;
      const prior = current?.cases || [];
      const existing = new Set(prior.map(c => c.action_id));
      const added = trace ? [...chosen].filter(id => !existing.has(id)).map(action_id => ({ action_id })) : [{ input: data.get("input") }];
      if (!added.length) throw new Error("Choose a call that is not already in this dataset.");
      const cases = [...prior, ...added];
      const saved = current ? await put<Revision>(path(current), snapshot(current, cases))
        : await post<Revision>(datasets, { name: data.get("name"), tags: split(String(data.get("tags") || "")),
            project: data.get("project") || undefined, cases });
      location.hash = link(saved) + "&case=" + prior.length;
    });
  }}>
    <h2>{trace ? "Add to dataset" : "New dataset"}</h2>
    <p>New cases start as drafts. Review the expected outcome before using it to evaluate a model.</p>
    <fieldset disabled={busy}>
      {trace ? <>
        <h3><a href={urlFor(trace)}>{trace}</a> · {chosen.size} of {calls.length} selected</h3>
        <p>Only original calls with replayable inputs are shown. Their contents stay in this ledger.</p>
        {calls.length > 1 && <button type="button" className="link-btn" onClick={() =>
          setChosen(new Set(chosen.size === calls.length ? [] : calls.map(c => c.action_id)))}>
          {chosen.size === calls.length ? "Clear selection" : "Select all"}</button>}
        {calls.map((c, i) => <label className="dataset-choice" key={c.action_id}>
          <input type="checkbox" checked={chosen.has(c.action_id)} onChange={e => {
            const next = new Set(chosen);
            if (e.target.checked) next.add(c.action_id); else next.delete(c.action_id);
            setChosen(next);
          }} />
          <span>Call {i + 1} · {c.model_id} <small>{promptText(c).slice(0, 220)}</small>
            <small>{c.content?.slice(0, 180) || c.tool_calls?.map(t => t.name).join(", ") || "No recorded answer"}</small></span>
        </label>)}
        {!!catalog.datasets.length && <label>Destination
          <select value={target} onChange={e => setTarget(e.target.value)}>
            <option value="">Create a new dataset</option>
            {catalog.datasets.map(d => <option key={d.dataset_id} value={d.dataset_id}>{d.name} · {d.project || "Unfiled"} · v{d.version}</option>)}
          </select>
        </label>}
      </> : <>
        <p>For a replay comparison, <a href="#/traces">open a trace</a> and choose Add to dataset. Standalone cases are for review and export.</p>
        <label>Standalone question<textarea name="input" required rows={3} /></label>
        {catalog.projects ? <label>Project<select name="project" required>{catalog.projects.map(p => <option key={p}>{p}</option>)}</select></label>
          : <label>Project (optional)<input name="project" /></label>}
      </>}
      {!target && <>
        <label>Dataset name<input name="name" required maxLength={120} placeholder="Returns policy" /></label>
        <label>Tags (optional, comma separated)<input name="tags" placeholder="support, returns" /></label>
      </>}
      <button className="compare-primary" disabled={!!trace && !chosen.size}>{target ? "Add cases" : "Create dataset"}</button>
      {alert}
    </fieldset>
  </form>;
}

function Reference({ item, copy }: { item: Example; copy?: (answer: string) => void }) {
  const [call, setCall] = useState<Call>();
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    if (item.action_id) getCall(item.action_id).then(c => { if (active) setCall(c); })
      .catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [item.action_id]);
  if (item.input) return <section className="dataset-card"><h3>Standalone input</h3><pre>{item.input}</pre></section>;
  if (!call) return <p>{error || "Loading recorded call…"}</p>;
  return <section className="dataset-card">
    <div className="compare-title"><h3>Original request</h3>{call.session_id &&
      <a href={urlFor(call.session_id)}>Open trace →</a>}</div>
    <pre>{promptText(call)}</pre>
    <h3>Recorded answer · {call.model_id}</h3>
    <pre>{call.content || "No answer text"}</pre>
    {!!call.tool_calls?.length && <p>Tools requested · {call.tool_calls.map(t => t.name).join(", ")}</p>}
    <small>The original model can be wrong. Check an independent source before verifying.</small>
    {copy && call.content && <button type="button" className="link-btn" onClick={() => copy(call.content!)}>Copy answer for review</button>}
  </section>;
}

function Review({ data, index, editable, refresh }: {
  data: Dataset; index: number; editable: boolean; refresh: (i: number) => void;
}) {
  const item = data.cases[index];
  const checks = item.checks;
  const { run, busy, alert } = useOperation();
  const [answer, setAnswer] = useState(checks.exact || checks.contains || "");
  const [mode, setMode] = useState(checks.exact ? "exact" : "contains");
  const [source, setSource] = useState(item.source);
  const [tools, setTools] = useState(checks.expected_tools ? checks.expected_tools.length ? "names" : "none" : "any");
  const [dirty, setDirty] = useState(false);
  const save = (form: HTMLFormElement, verify: boolean) => {
    const values = new FormData(form);
    void run(async () => {
      const rules: Example["checks"] = {};
      if (answer.trim()) {
        if (mode === "exact") rules.exact = answer; else rules.contains = answer;
      }
      if (checks.exact && checks.contains && values.get("additional")) rules.contains = String(values.get("additional"));
      if (values.get("excludes")) rules.excludes = String(values.get("excludes"));
      if (tools === "none") rules.expected_tools = [];
      if (tools === "names") {
        rules.expected_tools = split(String(values.get("names")));
        if (!rules.expected_tools.length) throw new Error("Enter the required tool names.");
        const args = String(values.get("arguments") || "").trim();
        if (args) {
          try { rules.expected_arguments = JSON.parse(args); }
          catch { throw new Error("Enter one JSON array with the arguments for each tool."); }
        }
      }
      const fields = String(values.get("fields") || "").trim();
      if (fields) {
        try { rules.expected_json = JSON.parse(fields); }
        catch { throw new Error("Structured fields need a valid JSON object."); }
      }
      const cases = data.cases.slice();
      cases[index] = { ...item, source, checks: rules, note: String(values.get("note")), verify,
        critical: values.has("critical"), rubric: String(values.get("rubric") ?? item.rubric ?? "") };
      await put(path(data), snapshot(data, cases));
      refresh(index);
    });
  };
  return <>
    <div className="compare-title">
      <h3>Case {index + 1} of {data.cases.length}</h3>
      <strong className={item.verified_by && !dirty ? "dataset-approved" : "muted"}>
        {dirty ? "Unsaved changes" : item.verified_by ? "Verified by " + item.verified_by + " · " + when(item.verified_at!) : "Needs review"}
      </strong>
    </div>
    <div className="dataset-grid">
      <Reference item={item} copy={editable && !busy ? value => { setMode("exact"); setAnswer(value); setDirty(true); } : undefined} />
      <form className="dataset-card" onChange={() => setDirty(true)} onSubmit={e => {
        e.preventDefault();
        save(e.currentTarget, (e.nativeEvent as SubmitEvent).submitter?.getAttribute("value") === "verify");
      }}>
        <h3>What should a correct response include?</h3>
        <fieldset disabled={!editable || busy}>
          <label>Answer check
            <select disabled={!!(checks.exact && checks.contains)} value={mode} onChange={e => setMode(e.target.value)}>
              <option value="contains">Includes a phrase (ignores capitalization)</option>
              <option value="exact">Matches the full answer</option>
            </select>
          </label>
          <label>{mode === "exact" ? "Expected answer" : "Required phrase"}
            <textarea rows={3} value={answer} placeholder={mode === "exact" ? "Enter the correct answer" : "e.g. 18 days left"}
              onChange={e => setAnswer(e.target.value)} />
          </label>
          {checks.exact && checks.contains && <label>Additional required phrase<input name="additional" defaultValue={checks.contains} /></label>}
          <small>{mode === "exact" ? "JSON formatting and key order may differ." : "Use a distinctive phrase. A partial match alone cannot prove correctness."}</small>
          <details open={!!checks.expected_tools || !!checks.expected_json || !!checks.excludes}>
            <summary>Tools, forbidden phrases and structured fields (optional)</summary>
            <label>Forbidden phrase<input name="excludes" defaultValue={checks.excludes} /></label>
            <label>Tool use<select value={tools} onChange={e => setTools(e.target.value)}>
              <option value="any">Any tools are fine</option><option value="names">Require specific tools</option><option value="none">No tools allowed</option>
            </select></label>
            {tools === "names" && <label>Tool names, separated by commas<input name="names" defaultValue={checks.expected_tools?.join(", ")} /></label>}
            {tools === "names" && <label>Exact tool arguments (optional)
              <textarea name="arguments" defaultValue={checks.expected_arguments ? JSON.stringify(checks.expected_arguments) : ""}
                placeholder='[{"order_id":"4821"}]' />
              <small>Use one object per tool, in the expected order. Leave empty to check names only.</small>
            </label>}
            <label>Required fields in a JSON answer<textarea name="fields" rows={2}
              defaultValue={checks.expected_json ? JSON.stringify(checks.expected_json) : ""} /></label>
            <small>Extra fields are allowed. Leave this empty for plain text.</small>
          </details>
          {item.action_id && <details open={!!item.rubric}>
            <summary>Meaning and grading rubric (optional)</summary>
            <label>Guidance for reviewers
              <textarea rows={2} name="rubric" defaultValue={item.rubric} maxLength={1600}
                placeholder="Accept equivalent wording. The refund must exclude the shipping fee." />
            </label>
            <small>This guidance goes to a judge only when you confirm a request. Keep private details out.</small>
          </details>}
          {item.action_id && <label className="critical-choice">
            <input type="checkbox" name="critical" defaultChecked={item.critical} />
            Critical case · Always block release if this case fails
          </label>}
          <label>How do you know?
            <select value={source} onChange={e => setSource(e.target.value)}>
              <option value="human">Human review</option><option value="business_rule">Business rule</option>
              <option value="outcome">Confirmed outcome</option><option value="external">External validation</option>
              <option value="import">Imported example</option>
            </select>
          </label>
          <label>Review note{["human", "import"].includes(source) ? " (optional)" : " (required to verify)"}
            <textarea name="note" defaultValue={item.note} maxLength={2000} placeholder="30-day policy minus 12 days since delivery" />
          </label>
          {editable && <>
            <small>Save a draft to remove approval. Verify only after checking the evidence. Every save creates a version.</small>
            <div className="compare-row">
              <button className="link-btn" value="draft">Save draft</button>
              <button className="compare-primary" value="verify">Verify and save</button>
            </div>
          </>}
        </fieldset>
        {alert}
      </form>
    </div>
    {editable && data.cases.length > 1 && <button className="link-btn" disabled={busy} onClick={() => {
      if (confirm("Remove this case from the next version? Older versions will keep it.")) void run(async () => {
        await put(path(data), snapshot(data, data.cases.filter((_, i) => i !== index)));
        refresh(0);
      });
    }}>Remove case</button>}
  </>;
}

function Detail({ data, canEdit, initial, job }: { job?: string; data: Dataset; canEdit: boolean; initial: number }) {
  const [index, choose] = useState(data.cases[initial] ? initial : 0);
  const { run, busy, alert } = useOperation();
  const editable = canEdit && data.version === data.versions[0].version;
  function refresh(i: number) {
    location.hash = link(data) + "&version=" + (data.version + 1) + "&case=" + i;
  }
  async function download() {
    const json = await get(path(data) + "/export?version=" + data.version);
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify(json)], { type: "application/json" }));
    a.download = "dataset-" + data.dataset_id + "-v" + data.version + ".json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  return <>
    <div className="compare-title">
      <h2>{data.name}</h2>
      <div className="compare-row">
        <select aria-label="Dataset version" value={data.version} onChange={e => { location.hash = link(data) + "&version=" + e.target.value; }}>
          {data.versions.map(v => <option key={v.version} value={v.version}>Version {v.version} · {when(v.created_at)}</option>)}
        </select>
        <button className="link-btn" disabled={busy || !data.case_count} onClick={() => run(download)}>Export JSON</button>
      </div>
    </div>
    <p>{[data.project || "Unfiled", ...data.tags].join(" · ")} · Saved by {data.created_by}</p>
    <p>{data.verified_count} of {data.case_count} verified. Replay linked cases together or compare models on a single source trace.</p>
    {data.version !== data.versions[0].version && <p>Historical version · <a href={link(data)}>Open latest version</a></p>}
    {data.case_count < data.original_count && <p role="alert">Some source calls were erased or expired. Save a new version with the remaining cases to evaluate again.</p>}
    <ThresholdSummary values={data.thresholds} />
    <a href={savingsUrl}>Cost optimization →</a>
    <BatchReplay initialJob={job} scope="dataset" refId={data.dataset_id} version={data.version} canEdit={canEdit} />
    {editable && <details>
      <summary>Set replay thresholds</summary>
      <form onSubmit={e => {
        e.preventDefault();
        const thresholds = thresholdValues(new FormData(e.currentTarget));
        void run(async () => {
          await put(path(data), { ...snapshot(data), thresholds });
          refresh(index);
        });
      }}>
        <ThresholdFields values={data.thresholds} />
        <button className="compare-primary" disabled={busy || !data.case_count}>Save thresholds as a new version</button>
      </form>
    </details>}
    {editable && <details>
      <summary>Manage dataset</summary>
      <form onSubmit={e => {
        e.preventDefault();
        const fields = new FormData(e.currentTarget);
        void run(async () => {
          await put(path(data), { ...snapshot(data), name: fields.get("name"), tags: split(String(fields.get("tags"))) });
          refresh(index);
        });
      }}>
        <label>Dataset name<input required name="name" defaultValue={data.name} /></label>
        <label>Tags, comma separated<input name="tags" defaultValue={data.tags.join(", ")} /></label>
        <button className="link-btn" disabled={busy || !data.case_count}>Save details</button>
        <button type="button" className="link-btn" disabled={busy} onClick={() => {
          if (confirm("Delete this dataset and all versions permanently? Source calls will remain.")) void run(async () => {
            await del(path(data) + "?version=" + data.version);
            location.hash = home;
          });
        }}>Delete dataset</button>
      </form>
    </details>}
    {alert}
    {data.cases.length > 1 && <label>Review case
      <select value={index} onChange={e => choose(Number(e.target.value))}>
        {data.cases.map((c, i) => <option key={i} value={i}>Case {i + 1} · {c.verified_by ? "Verified" : "Needs review"} · {(c.input || c.action_id)?.slice(0, 50)}</option>)}
      </select>
    </label>}
    {data.cases[index] && <Review key={index} data={data} index={index} editable={editable} refresh={refresh} />}
  </>;
}

export default function EvaluationsView({ route }: { route: string }) {
  const params = new URLSearchParams(route.split("?")[1]);
  if (params.get("view") === "savings") return <Opportunities />;
  return <DatasetPage params={params} />;
}

function DatasetPage({ params }: { params: URLSearchParams }) {
  const trace = params.get("trace") || "";
  const id = params.get("id");
  const version = params.get("version");
  const [state, setState] = useState<{ catalog: Catalog; data?: Dataset; calls: Call[] }>();
  const [error, setError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    if (id && !/^[a-f0-9-]{36}$/.test(id)) { setError("Invalid dataset link."); return; }
    const query = version ? "?version=" + encodeURIComponent(version) : "";
    Promise.all([
      get<Catalog>(datasets, abort.signal),
      id ? get<Dataset>(datasets + "/" + id + query, abort.signal) : undefined,
      trace ? get<Call[]>("/session/" + encodeURIComponent(trace), abort.signal) : [],
    ]).then(([catalog, data, calls]) => {
      if (!abort.signal.aborted) setState({ catalog, data, calls: calls.filter(eligible) });
    }).catch(e => { if (!abort.signal.aborted) setError(e.message); });
    return () => abort.abort();
  }, [id, version, trace]);
  const adding = trace || params.has("new");
  return <div className="main datasets"><div className="dataset-inner">
    {(adding || id) && <a href={home}>← All datasets</a>}
    {error ? <p role="alert">{error}</p> : !state ? <p>Loading datasets…</p> :
      state.data ? <Detail job={params.get("job") || undefined} data={state.data} canEdit={state.catalog.can_edit} initial={Number(params.get("case"))} /> :
      adding ? <AddCases catalog={state.catalog} trace={trace} calls={state.calls} /> : <Library catalog={state.catalog} />}
  </div></div>;
}
