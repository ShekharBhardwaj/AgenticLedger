import { useEffect, useState } from "react";
import { del, get } from "../api";
import "./gateway.css";

interface Route {
  rule: {
    provider: string; model: string; targets: Record<string, number>;
    tools?: boolean; max_bytes?: number; fallbacks?: string[]; semantic_cache?: boolean;
  };
  attempts: Record<string, number>;
  stats: Partial<Record<"requests" | "fallbacks" | "hits" | "misses" | "embedding_errors", number>>;
}
interface Report { routes: Route[]; entries: number; cache_enabled: boolean }

function Rule({ route: { rule, stats, attempts }, index }: { route: Route; index: number }) {
  const weights = Object.entries(rule.targets);
  const total = weights.reduce((sum, [, weight]) => sum + weight, 0);
  return <article className="gateway-rule">
    <div><b>{index + 1}. {rule.model} · {rule.provider}</b>
      <p className="muted">{rule.tools == null ? "With or without tools" : rule.tools ? "Tools supplied" : "No tools"}
        {rule.max_bytes && " · Up to " + rule.max_bytes.toLocaleString() + " bytes"}</p>
      <div>Requests · {stats.requests ?? 0} &nbsp; Fallback attempts · {stats.fallbacks ?? 0}</div>
      {rule.semantic_cache && <p className="muted">{stats.hits ?? 0} cache hits · {stats.misses ?? 0} misses
        {" · "}{stats.embedding_errors ?? 0} embedding errors</p>}
    </div>
    <div>{weights.map(([model, weight]) => <div className="gateway-weight" key={model}>
      <div><b>{model}</b><span>{Number((100 * weight / total).toFixed(2))}% target · Attempts {attempts[model] ?? 0}</span></div>
      <progress aria-label={"Target weight for " + model} value={weight} max={total} />
    </div>)}
      {rule.fallbacks?.length ? <div>Fallback order · {rule.fallbacks.map(model =>
        model + " (attempts " + (attempts[model] ?? 0) + ")").join(" → ")}</div> : <div className="muted">No fallback</div>}
    </div>
  </article>;
}

export default function GatewayPanel() {
  const [data, setData] = useState<Report>();
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setBusy(true);
    setError("");
    get<Report>("/api/gateway", controller.signal)
      .then(report => { if (!controller.signal.aborted) setData(report); })
      .catch(e => { if (!controller.signal.aborted) { setError(e.message); setData(undefined); } })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [refresh]);

  async function clearCache() {
    if (!confirm("Clear all cached gateway answers on this worker? The next requests may incur model costs.")) return;
    setBusy(true);
    try {
      await del("/api/gateway/cache");
      setRefresh(n => n + 1);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not clear the cache.");
      setBusy(false);
    }
  }

  return <section className="settings-section gateway-panel" aria-label="Intelligent gateway">
    <div className="section-title">Intelligent gateway</div>
    {error && <p role="alert">{error}</p>}
    {data && !data.routes.length ? <p className="muted">No routing rules. Calls use their requested models.
      Add <code>[[gateway.routes]]</code> to the configuration file and restart to enable routing.</p> : <>
      <div className="gateway-controls">
        <button className="link-btn" disabled={busy} onClick={() => setRefresh(n => n + 1)}>Refresh gateway</button>
        {data && (data.cache_enabled ? <>
          <span>{data.entries} cached answers</span>
          <button className="link-btn" disabled={busy || !data.entries} onClick={clearCache}>Clear cache</button>
        </> : <span>Semantic cache off</span>)}
      </div>
      {data && <>
        <p className="muted">The first matching rule chooses a model on the same upstream. Percentages show configured
          shares. Attempt counts include retries on this worker since startup.</p>
        {data.routes.map((route, index) => <Rule key={index} route={route} index={index} />)}
      </>}
    </>}
  </section>;
}
