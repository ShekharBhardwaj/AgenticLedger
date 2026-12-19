import { useEffect, useState } from "react";
import { Activity, ArrowRight, History, KeyRound, Plus, RefreshCw, Route, Server } from "lucide-react";
import { del, get, health, plural } from "../api";
import GatewayAccess from "./GatewayAccess";
import GatewayEditor from "./GatewayEditor";
import TryRoute from "./GatewayPreview";
import { condition, providerName, Report, share, Traffic } from "./gateway";

interface Revision { version: number; actor: string; created: number; rule_count: number; restored_from: number | null }
const pages = [
  { label: "Routes", icon: Route }, { label: "Providers & models", icon: Server },
  { label: "Team keys", icon: KeyRound }, { label: "History", icon: History },
];

function RouteCard({ route: { rule, stats, attempts }, index, edit }: {
  route: Traffic; index: number; edit?: () => void;
}) {
  const weights = Object.entries(rule.targets);
  const total = weights.reduce((sum, [, weight]) => sum + weight, 0);
  return <article className="gw-box gateway-rule">
    <div>
      <div className="gw-line"><h4><span className="gw-index">{index + 1}</span>{rule.model}</h4>
        {edit && <button aria-label={`Edit rule ${index + 1}`} onClick={edit}>Edit</button>}
      </div>
      <p>{providerName(rule.provider)} · {condition(rule)}</p>
      <div>Requests · {stats.requests ?? 0} &nbsp; Fallback attempts · {stats.fallbacks ?? 0}</div>
      {rule.semantic_cache && <p>{stats.hits ?? 0} cache hits · {stats.misses ?? 0} misses
        {" · "}{stats.embedding_errors ?? 0} embedding errors</p>}
    </div>
    <div>{weights.map(([model, weight]) => <div className="gateway-weight" key={model}>
      <div><strong>{model}</strong><span>{share(weight, total)} target · Attempts {attempts[model] ?? 0}</span></div>
      <progress aria-label={"Target weight for " + model} value={weight} max={total} />
    </div>)}
      <p>{rule.fallbacks?.length ? "Fallback order · " + rule.fallbacks.map(model =>
        model + " (attempts " + (attempts[model] ?? 0) + ")").join(" → ") : "No fallback"}</p>
    </div>
  </article>;
}

function Providers({ report }: { report: Report }) {
  return <>
    <h3>Providers &amp; models</h3>
    <p>{report.demo ? "Simulated provider. No external model service is connected." : report.automatic ?
      "Automatic routing selects a provider by API path." : "Requests use the upstream configured on the proxy."}
      {" "}Rules and fallbacks use the same upstream and credentials. Check availability with your provider.</p>
    <div className="gw-grid">
      {["openai", "anthropic"].map(provider => {
        const routes = report.routes.filter(r => r.rule.provider === provider);
        const models = Array.from(new Set(routes.flatMap(({ rule }) => [...Object.keys(rule.targets), ...(rule.fallbacks ?? [])])));
        return <section key={provider} className="gw-box">
          <h4>{providerName(provider)} format</h4>
          <p>{provider === "openai" ? "/v1/chat/completions · /v1/responses" : "/v1/messages"}</p>
          <strong>Configured targets and fallbacks</strong>
          {models.length ? <ul>{models.map(model => <li key={model}>{model}</li>)}</ul> : <p>No routes configured.</p>}
        </section>;
      })}
    </div>
    <h3>Fleet policy</h3>
    <p>Every request must satisfy the fleet rules and any additional limits on its team key.</p>
    <div className="gw-box">
      {Object.entries(report.policy).map(([key, values]) => <div key={key} className="gw-line">
        <strong>{key.replace("allow_", "Allowed ").replace("deny_", "Denied ")}</strong><span>{values.join(", ") || "No list configured"}</span>
      </div>)}
      <p>Daily fleet budget · {report.budget_daily == null ? "Unset" : "$" + report.budget_daily + " · " + report.budget_action}</p>
      <a href="#/settings/config?q=AGENTICLEDGER_UPSTREAM_URL">Upstream settings →</a>{" · "}
      <a href="#/settings/config?q=policy">Policy settings →</a>{" · "}
      <a href="#/settings/governance">Approvals and budgets →</a>{" · "}
      <a href="#/settings/agents">Agent permissions →</a>
    </div>
  </>;
}

function Versions({ report, restore }: { report: Report; restore: (id: number) => void }) {
  const [items, setItems] = useState<Revision[]>();
  const [error, fail] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    get<Revision[]>("/api/gateway/history", controller.signal)
      .then(rows => { if (!controller.signal.aborted) setItems(rows); })
      .catch(e => { if (!controller.signal.aborted) fail(e.message); });
    return () => controller.abort();
  }, [report.version]);
  return <>
    <h3>Version history</h3>
    <p>Review up to 50 recent versions. Restoring creates a new version and preserves the history.</p>
    <div className="gw-box gw-line">
      <div><strong>Startup configuration</strong><p>Use the current environment or configuration file again.</p></div>
      {report.startup ? <b>Active</b> : <button disabled={!report.audit_enabled} onClick={() => restore(0)}>Restore startup</button>}
    </div>
    {error && <p role="alert">{error}</p>}
    {items?.length === 0 && <p>Published routes will appear here.</p>}
    {items?.map(item => <div className="gw-box gw-line" key={item.version}>
      <div><strong>Version {item.version}</strong> · {plural(item.rule_count, "rule")}
        {item.restored_from != null && (item.restored_from ? " · From version " + item.restored_from : " · Returned to startup")}
        <p>{new Date(item.created * 1000).toLocaleString()} · {item.actor}</p></div>
      {item.version === report.version ? <b>Active</b> :
        <button disabled={!report.audit_enabled} onClick={() => restore(item.version)}>Restore version {item.version}</button>}
    </div>)}
    <a href="#/settings/audit">Open audit trail →</a>
  </>;
}

export default function GatewayPanel() {
  const [data, setData] = useState<Report>();
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [live, setLive] = useState(false);
  const [testing, setTesting] = useState(false);
  const [page, setPage] = useState("Routes");
  const [editor, setEditor] = useState<{ start?: number; restore?: number }>();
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

  useEffect(() => {
    if (!live || busy || editor || page !== "Routes" || !data) return;
    const timer = window.setTimeout(() => {
      if (!document.hidden) setRefresh(n => n + 1);
      else setLive(false);
    }, 5000);
    return () => window.clearTimeout(timer);
  }, [live, busy, data, editor, page]);

  async function operate(work: () => Promise<string>) {
    setBusy(true);
    setMessage("");
    setError("");
    try {
      setMessage(await work());
      setRefresh(n => n + 1);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Operation failed.");
      setBusy(false);
    }
  }

  function clearCache() {
    if (confirm("Clear all cached gateway answers on this worker? The next requests may incur model costs.")) {
      void operate(async () => {
        await del("/api/gateway/cache");
        return "Cached answers cleared.";
      });
    }
  }

  function demoRequest(split: boolean) {
    void operate(async () => {
      if (!(await health()).demo_dataset) throw new Error("Open the support desk demo to try a simulated request.");
      const models: string[] = [];
      for (let i = 0; i < (split ? 4 : 1); i++) {
        const messages = [{ role: "user", content: "Where is my order 5183? Will it arrive on Friday?" }];
        if (split) messages.push({ role: "assistant", content: "The carrier confirmed Friday." });
        const result = await fetch("/v1/chat/completions", {
          method: "POST", headers: { "Content-Type": "application/json",
            "x-agenticledger-session-id": split ? `gateway-answer-${i + 1}` : "gateway-5183" },
          body: JSON.stringify({ model: "support-auto", messages,
            tools: split ? undefined : [{ type: "function", function: { name: "lookup_order", parameters: { type: "object" } } }],
          }),
        });
        if (!result.ok) throw new Error("Demo request failed (HTTP " + result.status + "). Check routing and budgets.");
        const attempts = result.headers.get("x-agenticledger-attempts");
        if (!attempts) return "Order 5183 passed through without a matching rule.";
        const model = result.headers.get("x-agenticledger-model")!;
        if (!split) return `Order 5183 · ${model} responded after ${plural(Number(attempts), "attempt")}. No tool ran.`;
        models.push(model);
      }
      return "Four simulated replies · " + Array.from(new Set(models), model =>
        model + " × " + models.filter(name => name === model).length).join(" · ");
    });
  }

  const routes = data?.routes ?? [];
  const count = (key: "requests" | "fallbacks") => routes.reduce((n, row) => n + (row.stats[key] ?? 0), 0);
  return <div className="reports"><section className="gateway-panel" aria-label="Intelligent gateway">
    <div className="gw-line">
      <h2 className="page-title">Gateway</h2>
      <a href="#/overview">Managed providers &amp; trials →</a>
      {!editor && <div className="gw-actions">
        <button disabled={busy} onClick={() => setRefresh(n => n + 1)}><RefreshCw size={14} aria-hidden />Refresh gateway</button>
        {data?.audit_enabled && page === "Routes" && <button disabled={busy} className="gw-primary"
          onClick={() => setEditor({ start: routes.length })}><Plus size={16} aria-hidden />Add route</button>}
      </div>}
    </div>
    {error && <p role="alert">{error} {!data && "Gateway requires fleet admin access. Check Dashboard access key and try again."}</p>}
    {busy && !data && <p>Loading gateway…</p>}
    {data && <>
      {editor ? <GatewayEditor report={data} {...editor} close={() => { setEditor(undefined); setRefresh(n => n + 1); }} published={version => {
        setEditor(undefined); setPage("Routes"); setMessage("Version " + version + " published. New requests use these routes.");
        setData(undefined); setRefresh(n => n + 1);
      }} /> : <>
        <p>Choose which models handle requests, set fallback order and control team access. Fleet admin access is required.</p>
        <nav className="gw-nav" aria-label="Gateway sections">
          {pages.map(({ label, icon: Icon }) => <button key={label} aria-current={page === label ? "page" : undefined}
            onClick={() => { setPage(label); setMessage(""); }}><Icon size={16} aria-hidden />{label}</button>)}
        </nav>
        {message && <div role="status">{message}</div>}
        {!data.audit_enabled && <p className="gw-warning">Enable audit logging to publish or restore routes.</p>}
        {page === "Providers & models" ? <Providers report={data} /> : page === "Team keys" ? <GatewayAccess report={data} /> :
          page === "History" ? <Versions report={data} restore={restore => setEditor({ restore })} /> : <>
            {data.demo && <div className="gw-demo gw-line">
              <div><strong>Try the support desk</strong>
                <p>Send one order lookup to test fallback, or four replies without tools to see the split.</p>
              </div>
              <div className="gw-actions">
                <button disabled={busy} onClick={() => demoRequest(false)}>Run demo request <ArrowRight size={15} aria-hidden /></button>
                <button disabled={busy} onClick={() => demoRequest(true)}>Test traffic split</button>
              </div>
            </div>}
            <div className="gw-line">
              <h3>Routing rules <span className="gw-chip">{data.startup ? "Startup" : "Published"} · v{data.version}</span></h3>
              <button aria-expanded={testing} onClick={() => setTesting(!testing)}>{testing ? "Close preview" : "Preview request"}</button>
            </div>
            {testing && <TryRoute key={data.version} rules={routes.map(row => row.rule)} />}
            <p>Rules run in order. The first match wins. Unmatched requests keep their requested model.</p>
            <div className="gw-counts"><Activity size={16} aria-hidden /> {plural(count("requests"), "routed request")}
              <span>{plural(count("fallbacks"), "fallback attempt")}</span>
              <label className="gw-inline"><input type="checkbox" checked={live} onChange={e => setLive(e.target.checked)} />Refresh every 5 seconds</label>
              <span>{data.cache_enabled ? data.entries + " cached answers" : "Semantic cache off"}</span>
              {data.cache_enabled && <button disabled={busy || !data.entries} onClick={clearCache}>Clear cache</button>}
            </div>
            {routes.length ? routes.map((route, index) => <RouteCard key={index} route={route} index={index}
              edit={data.audit_enabled && !busy ? () => setEditor({ start: index }) : undefined} />) :
              <div className="gw-box"><h4>Set up your first route</h4>
                <p>Choose Add route. Enter the alias your app requests and one model your provider supports. Add a second target to split traffic.</p></div>}
            <p>Counts cover this worker since startup or the last publish. Attempts include retries.</p>
          </>}
      </>}
    </>}
  </section></div>;
}
