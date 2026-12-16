import { useEffect, useState } from "react";
import { fmtUsd, get, plural, replayModels, replayTargets, ReplayTarget } from "../api";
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

export default function NewReplay({ scope, refId, version, starting, run }: {
  scope: "session" | "run" | "dataset"; refId: string; version?: number; starting: boolean;
  run: (model: string, provider: string, selection?: string) => void;
}) {
  const dataset = scope === "dataset";
  const params = scope + "_id=" + encodeURIComponent(refId) + (dataset ? "&version=" + version : "");
  const [available, setAvailable] = useState<Preview>();
  const [targets, setTargets] = useState<ReplayTarget[]>([]);
  const [provider, setProvider] = useState("");
  const [models, setModels] = useState<string[]>([]);
  const [model, setModel] = useState("");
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
          setProvider(config.targets[0].provider);
        }
      }).catch((e) => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [params]);

  useEffect(() => {
    if (!provider) return;
    let active = true;
    replayModels(provider).then((r) => { if (active) setModels(r.models); })
      .catch(() => { if (active) setModels([]); });
    return () => { active = false; };
  }, [provider]);

  const preview = async () => {
    setBusy(true);
    setError("");
    try {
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
      <div className="compare-row">
        <label>Destination
          <select aria-label="Replay destination" value={provider} onChange={(e) => {
            setProvider(e.target.value); setModel(""); setModels([]); setReview(undefined); setError("");
          }}>
            <option value="">Detect from model</option>
            {targets.map((t) => <option key={t.provider} value={t.provider}>
              {t.local ? "Local" : t.provider} · {t.host}
            </option>)}
          </select>
        </label>
        <label>Model
          <input aria-label="Replay model" placeholder="Choose or type a model ID" list="comparison-models"
            value={model} onChange={(e) => { setModel(e.target.value); setReview(undefined); setError(""); }} />
          <datalist id="comparison-models">{models.map((m) => <option key={m} value={m} />)}</datalist>
        </label>
        {!review && <button className="compare-primary" disabled={!model.trim()} onClick={preview}>
          {busy ? "Checking…" : "Review cost"}
        </button>}
      </div>
      {models.length > 0 && <div className="model-suggestions">
        {models.slice(0, 4).map((m) => <button key={m} className="link-btn" aria-pressed={model === m}
          onClick={() => { setModel(m); setReview(undefined); setError(""); }}>{m}</button>)}
      </div>}
      {!review && <p>Review the estimate before sending any recorded inputs.</p>}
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
