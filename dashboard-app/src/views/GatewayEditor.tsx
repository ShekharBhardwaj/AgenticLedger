import { useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import TryRoute from "./GatewayPreview";
import { post } from "../api";
import { describe, Report, Rule, share } from "./gateway";

type Target = { name: string; weight: string };
type Draft = Omit<Rule, "targets"> & { targets: Target[] };
interface Review { routes: Rule[]; warnings: string[] }

function edit(rule: Rule): Draft {
  return { ...rule, targets: Object.entries(rule.targets).map(([name, weight]) => ({ name, weight: String(weight) })) };
}

function serialize(draft: Draft, index: number): Rule {
  const names = draft.targets.map(item => item.name.trim());
  if (new Set(names).size !== names.length) throw new Error(`Rule ${index + 1} has duplicate target models.`);
  return { ...draft, model: draft.model.trim(), fallbacks: draft.fallbacks?.map(name => name.trim()),
    targets: Object.fromEntries(draft.targets.map(({ weight }, i) => [names[i], Number(weight)])) };
}

function RuleFields({ rule, change, cache }: { rule: Draft; change: (patch: Partial<Draft>) => void; cache: boolean }) {
  const total = rule.targets.reduce((sum, entry) => sum + Number(entry.weight), 0);
  function update(index: number, patch: Partial<Target>) {
    change({ targets: rule.targets.map((entry, i) => i === index ? { ...entry, ...patch } : entry) });
  }
  return <>
    <div className="gw-grid">
      <label>Provider format
        <select value={rule.provider} onChange={e => change({ provider: e.target.value, semantic_cache: undefined })}>
          <option value="openai">OpenAI</option><option value="anthropic">Anthropic</option>
        </select>
      </label>
      <label>Requested model or alias
        <input required maxLength={256} value={rule.model} placeholder="support-auto"
          onChange={e => change({ model: e.target.value })} />
      </label>
      <label>Match requests
        <select value={String(rule.tools ?? "any")} onChange={e => change({
          tools: e.target.value === "any" ? undefined : e.target.value === "true",
          semantic_cache: e.target.value === "true" ? undefined : rule.semantic_cache,
        })}>
          <option value="any">With or without tools</option><option value="true">With tools</option>
          <option value="false">Without tools</option>
        </select>
      </label>
      <label>Maximum bytes (optional)
        <input type="number" min="1" max={Number.MAX_SAFE_INTEGER} placeholder="Any size" value={rule.max_bytes ?? ""}
          onChange={e => change({ max_bytes: e.target.value ? Number(e.target.value) : undefined })} />
      </label>
    </div>
    <h4>Split traffic</h4>
    <p>Use model IDs from this provider. Weights of 3 and 1 give a 75% and 25% split over time.</p>
    {rule.targets.map((entry, i) => <div className="gw-target" key={i}>
      <label>Target model {i + 1}
        <input required value={entry.name} maxLength={256} placeholder="Model ID" onChange={e => update(i, { name: e.target.value })} />
      </label>
      <label>Weight
        <input required type="number" value={entry.weight} min="1" max="10000" onChange={e => update(i, { weight: e.target.value })} />
      </label>
      <output>{total > 0 && Number(entry.weight) > 0 ? share(Number(entry.weight), total) : "—"}</output>
      {rule.targets.length > 1 && <button type="button" aria-label={`Remove target ${i + 1}`}
        onClick={() => change({ targets: rule.targets.filter((_, n) => n !== i) })}><Trash2 size={15} /></button>}
    </div>)}
    {rule.targets.length < 16 && <button type="button" onClick={() => change({
      targets: [...rule.targets, { name: "", weight: "1" }],
    })}><Plus size={15} aria-hidden />Add target</button>}
    <label className="gw-fallback">Fallback models (optional)
      <input placeholder="First choice, second choice" value={rule.fallbacks?.join(",") ?? ""}
        onChange={e => change({ fallbacks: e.target.value ? e.target.value.split(",") : [] })} />
    </label>
    <p>Enter up to three other models in retry order, separated by commas. Retries stay on the same upstream.</p>
    {(cache || rule.semantic_cache) && rule.provider === "openai" && !rule.tools &&
      <label className="gw-inline"><input type="checkbox" checked={!!rule.semantic_cache}
        onChange={e => change({ semantic_cache: e.target.checked })} />Allow semantic caching for eligible FAQ requests</label>}
  </>;
}

export default function GatewayEditor({ report, start, restore, close, published }: {
  report: Report; start?: number; restore?: number; close: () => void; published: (version: number) => void;
}) {
  const previous = report.routes.map(r => r.rule);
  const [draft, setDraft] = useState(() => {
    const rows = previous.map(edit);
    if (start === rows.length) rows.push(edit({ provider: "openai", model: "", targets: { "": 1 } }));
    return rows;
  });
  const [selected, select] = useState(start ?? 0);
  const [review, setReview] = useState<Review>();
  const [error, fail] = useState("");
  const [busy, setBusy] = useState(false);
  const restoring = restore !== undefined;
  const form = useRef<HTMLFormElement>(null);
  useEffect(() => {
    const target = review || restoring ? form.current : form.current?.querySelector(".gw-rule-name[aria-expanded=true]");
    if (review || restoring) form.current?.querySelector("h3")?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "start" });
  }, [review, restoring, selected]);

  function move(index: number, delta: number) {
    const items = [...draft];
    items.splice(index + delta, 0, ...items.splice(index, 1));
    setDraft(items);
    select(index + delta);
  }

  async function submit() {
    setBusy(true);
    fail("");
    try {
      const body = restoring ? { restore } : { routes: review?.routes ?? draft.map(serialize) };
      const payload = { version: report.version, ...body };
      if (review) {
        const result = await post<{ version: number }>("/api/gateway/publish", payload);
        published(result.version);
      } else {
        setReview(await post<Review>("/api/gateway/preview", payload));
      }
    } catch (e) { fail(e instanceof Error ? e.message : "Could not update routing."); }
    finally { setBusy(false); }
  }

  return <form ref={form} className="gw-editor" onSubmit={e => { e.preventDefault(); if (!busy && !review) void submit(); }}>
    <div className="gw-line">
      <h3 tabIndex={-1}>{review ? "Review changes" : restoring ? "Restore routing" : "Edit routing"}</h3>
      <button type="button" disabled={busy} onClick={close}>{review || restoring ? "Cancel" : "Discard draft"}</button>
    </div>
    <p>Live version {report.version} stays active until you publish. Leaving Gateway discards this draft.</p>
    {restoring && <p>Restore {restore === 0 ? "the current startup configuration" : "version " + restore} as a new version.</p>}
    {!restoring && !review && <fieldset disabled={busy}>
      <p>The first matching rule wins. Put specific rules first and a general rule last for each alias.</p>
      {draft.map((rule, index) => <article key={index} className="gw-box">
        <div className="gw-line">
          <button className="gw-rule-name" type="button" aria-expanded={selected === index}
            onClick={() => select(selected === index ? -1 : index)}>{index + 1}. {rule.model || "New rule"}</button>
          <div className="gw-actions">
            <button type="button" aria-label={`Move rule ${index + 1} up`} disabled={!index} onClick={() => move(index, -1)}><ArrowUp size={16} /></button>
            <button type="button" aria-label={`Move rule ${index + 1} down`} disabled={index === draft.length - 1} onClick={() => move(index, 1)}><ArrowDown size={16} /></button>
            <button type="button" aria-label={`Remove rule ${index + 1}`} onClick={() => {
              setDraft(draft.filter((_, i) => index !== i)); select(-1);
            }}><Trash2 size={16} /></button>
          </div>
        </div>
        {selected === index && <RuleFields rule={rule} cache={report.cache_enabled} change={patch =>
          setDraft(draft.map((row, i) => index === i ? { ...row, ...patch } : row))} />}
      </article>)}
      <button type="button" disabled={draft.length >= 128} onClick={() => {
        select(draft.length);
        setDraft([...draft, edit({ provider: "openai", model: "", targets: { "": 1 } })]);
      }}><Plus size={16} aria-hidden />Add rule</button>
    </fieldset>}
    {review && <div className="gw-box">
      <h4>Proposed routing · {review.routes.length} rules</h4>
      <ol>{review.routes.map((rule, i) => <li key={i}>{describe(rule)}</li>)}</ol>
      {!review.routes.length && <p className="gw-warning">This removes all routing rules. Requests will keep the model sent by the client.</p>}
      <details><summary>Compare with live version {report.version}</summary>
        {previous.length ? <ol>{previous.map((rule, i) => <li key={i}>{describe(rule)}</li>)}</ol> : <p>No live rules.</p>}
      </details>
      {review.routes.length > 0 && <details><summary>Preview a request against these changes</summary>
        <TryRoute rules={review.routes} />
      </details>}
      {review.warnings.map((warning, i) => <p key={i} className="gw-warning">{warning}</p>)}
      <p>Unmatched requests keep their original model. Check model availability and pricing with your provider. Review sends no model requests.</p>
      <p>Publishing affects new requests immediately, clears cached answers and resets the displayed rule counters.
        {restore === 0 ? " Startup settings will control routing again." : " This version overrides startup routes across restarts."}</p>
    </div>}
    {error && <p role="alert">{error}</p>}
    <div className="gw-actions gw-footer">
      {!review ? <button className="gw-primary" type="submit" disabled={busy}>Review changes</button> : <>
        {!restoring && <button type="button" disabled={busy} onClick={() => { setReview(undefined); fail(""); }}>Keep editing</button>}
        <button type="button" className="gw-primary" disabled={busy || (!restoring && !!review.warnings.length)}
          onClick={() => void submit()}>Publish version {report.version + 1}</button>
      </>}
    </div>
  </form>;
}
