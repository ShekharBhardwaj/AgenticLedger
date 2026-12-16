import { useEffect, useId, useState } from "react";
import { Candidate, ComparisonPreview, fmtUsd, get, plural, post, replayModels, replayTargets, ReplayTarget } from "../api";
import WhatIf from "./WhatIf";

interface Preview {
  eligible: number;
  total: number;
  skipped: Record<string, number>;
  provider: string | null;
  blocked: string | null;
  estimated_cost_usd: number | null;
  selection?: string;
}

function ModelPicker({ value, targets, index, update, remove }: {
  value: Candidate; targets: ReplayTarget[]; index: number;
  update: (value: Candidate) => void; remove?: () => void;
}) {
  const { model, provider } = value;
  const list = useId();
  const [models, setModels] = useState<string[]>([]);
  useEffect(() => {
    let active = true;
    setModels([]);
    if (provider) replayModels(provider).then(r => { if (active) setModels(r.models); })
      .catch(() => { if (active) setModels([]); });
    return () => { active = false; };
  }, [provider]);

  return <div role="group" aria-label={"Candidate " + (index + 1)}>
    <div className="compare-row">
      <label>Destination
        <select aria-label="Replay destination" value={provider}
          onChange={e => update({ provider: e.target.value, model: "" })}>
          <option value="">Detect from model</option>
          {targets.map(t => <option key={t.provider} value={t.provider}>
            {t.local ? "Local" : t.provider} · {t.host}
          </option>)}
        </select>
      </label>
      <label>Model
        <input aria-label="Replay model" placeholder="Choose or type a model ID" list={list}
          value={model} onChange={e => update({ provider, model: e.target.value })} />
        <datalist id={list}>{models.map(m => <option key={m} value={m} />)}</datalist>
      </label>
      {remove && <button className="link-btn" onClick={remove}>Remove model</button>}
    </div>
    {models.length > 0 && <div className="model-suggestions">
      {models.slice(0, 4).map(m => <button key={m} className="link-btn" aria-pressed={model === m}
        onClick={() => update({ model: m, provider })}>{m}</button>)}
    </div>}
  </div>;
}

export default function NewReplay({ scope, refId, version, starting, run, compare }: {
  scope: "session" | "run" | "dataset"; refId: string; version?: number; starting: boolean;
  run: (model: string, provider: string, selection?: string) => void;
  compare: (preview: ComparisonPreview) => void;
}) {
  const dataset = scope === "dataset";
  const params = scope + "_id=" + encodeURIComponent(refId) + (dataset ? "&version=" + version : "");
  const [available, setAvailable] = useState<Preview>();
  const [targets, setTargets] = useState<ReplayTarget[]>([]);
  const [candidates, setCandidates] = useState<Candidate[]>([{ model: "", provider: "" }]);
  const [comparison, setComparison] = useState<ComparisonPreview>();
  const { model, provider } = candidates[0];
  const [review, setReview] = useState<Preview>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    Promise.all([get<Preview>("/api/replay/preview?" + params), replayTargets()])
      .then(([data, config]) => {
        if (!active) return;
        setAvailable(data);
        setTargets(config.targets);
        if (!data.blocked && config.targets.length === 1 && !config.same_provider) {
          setCandidates([{ model: "", provider: config.targets[0].provider }]);
        }
      }).catch((e) => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [params]);

  const edit = (next: Candidate[]) => {
    setReview(undefined);
    setComparison(undefined);
    setError("");
    setCandidates(next);
  };

  const preview = async () => {
    setBusy(true);
    setError("");
    try {
      if (dataset && candidates.length > 1) {
        setComparison(await post<ComparisonPreview>("/api/replay/compare/preview", {
          dataset_id: refId, version, candidates,
        }));
        return;
      }
      const query = new URLSearchParams({ model: model.trim(), provider });
      setReview(await get<Preview>("/api/replay/preview?" + params + "&" + query));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to check replay availability.");
    } finally {
      setBusy(false);
    }
  };

  if (!available) return error ? <div role="alert">{error}</div> : <div role="status">Checking recorded inputs…</div>;
  const info = review ?? available;
  const destination = targets.find((t) => t.provider === review?.provider);
  return <>
    <h3>{dataset ? "Replay verified cases · v" + version : "Compare with another model"}</h3>
    {dataset && <p>Each eligible case uses its saved conversation. The report uses this version’s verified checks and thresholds.</p>}
    {info.total > 0 && <p>{info.eligible} of {plural(info.total, dataset ? "case" : "call")} can be replayed.
      {Object.entries(info.skipped).map(([why, n]) => <span key={why}> Skipping {n} ({why}).</span>)}</p>}
    {available.blocked && <p>{available.blocked}</p>}
    {!available.blocked && <fieldset disabled={starting || busy}>
      {candidates.map((candidate, i) => <ModelPicker key={i} value={candidate} targets={targets} index={i}
        update={next => edit(candidates.map((c, at) => at === i ? next : c))}
        remove={i ? () => edit(candidates.filter((_, at) => at !== i)) : undefined} />)}
      <div className="compare-row">
        {dataset && candidates.length < 4 && <button className="link-btn"
          onClick={() => edit([...candidates, { model: "", provider }])}>+ Add model</button>}
        {!review && !comparison && <button className="compare-primary"
          disabled={candidates.some(c => !c.model.trim())} onClick={preview}>
          {busy ? "Checking…" : "Review cost"}
        </button>}
      </div>
      {!review && !comparison && <p>Review the estimate before sending any recorded inputs.</p>}
      {comparison && <div className="compare-confirm" role="status">
        <b>{comparison.requests} requests · {comparison.eligible} cases × {comparison.candidates.length} models</b>
        {comparison.candidates.map(c => <div key={JSON.stringify([c.provider, c.model])} className="compare-title">
          <span>{c.model} · {c.provider} {targets.find(t => t.provider === c.provider)?.host}</span>
          <strong>{fmtUsd(c.estimated_cost_usd)}</strong>
        </div>)}
        <p>{comparison.estimated_cost_usd == null ? "Total unavailable. Some models have no price." :
          "Estimated total " + fmtUsd(comparison.estimated_cost_usd)} Based on recorded tokens. Actual charges may vary.</p>
        <p>Each destination receives the same recorded conversations. Tools won’t run. Routing stays unchanged.</p>
        <button className="compare-primary" onClick={() => {
          compare(comparison);
          setComparison(undefined);
        }}>Run {comparison.candidates.length} models</button>
      </div>}
      {review && <div className="compare-confirm" role="status">
        <b>{review.estimated_cost_usd == null ? "Estimate unavailable" :
          "Estimated cost " + fmtUsd(review.estimated_cost_usd)}</b>
        <p>Based on the original token counts. Actual usage may vary.</p>
        {review.blocked ? <p>{review.blocked}</p> : <>
          <p>This sends {plural(review.eligible, "recorded input")} to <strong>{model.trim()}</strong> on{" "}
            <strong>{destination?.host ?? review.provider}</strong>. Each call uses its original context.
            Tools won’t run. {destination?.local ? "The destination is local." : "Provider charges may apply."}</p>
          <button className="compare-primary" disabled={!review.provider || (dataset && !review.selection)} onClick={() => {
            if (review.provider) {
              run(model.trim(), review.provider, review.selection);
              setReview(undefined);
            }
          }}>{starting ? "Starting…" : dataset ? "Run dataset replay" : "Run comparison"}</button>
        </>}
      </div>}
      {error && <div className="replay-error" role="alert">{error}</div>}
    </fieldset>}
    {!dataset && available.total > 0 && (available.blocked
      ? <WhatIf params={params} />
      : <details><summary>Estimate cost only</summary><WhatIf params={params} /></details>)}
  </>;
}
