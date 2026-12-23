import { useEffect, useState } from "react";
import { Call, fmtUsd, get } from "./api";
import { countedCost, isEstimate } from "./cost";

type Category = "input" | "output" | "cache_read" | "cache_write" | "cache_write_1h";
type Quantities = Record<Category, number | null>;
interface Evidence {
  source: string;
  model_id: string;
  pattern?: string | null;
  convention: string;
  usage: Quantities & { reasoning?: number | null };
  rates: Quantities | null;
  reason?: string;
}
type Explained = Call & { pricing_evidence?: Evidence | null };
const categories: [Category, string][] = [
  ["input", "New input"], ["output", "Output"], ["cache_read", "Cache reads"],
  ["cache_write", "Standard writes"], ["cache_write_1h", "1-hour writes"],
];
const exact = (n: number | null | undefined) =>
  n == null ? "—" : n.toLocaleString("en-US", { maximumFractionDigits: 12 });

/** Request pricing only when opened. Never substitute today's catalog
 *  for the rates that produced a recorded amount. */
export default function PricingEvidence({ actionId }: { actionId: string }) {
  const [call, setCall] = useState<Explained | null>(null);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setFailed(false);
    get<Explained>(`/explain/${encodeURIComponent(actionId)}`, signal)
      .then((r) => { if (!signal.aborted) setCall(r); })
      .catch(() => { if (!signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [actionId, retry]);
  if (failed) return <p role="alert">Could not load recorded pricing.{" "}
    <button className="link-btn" onClick={() => setRetry((n) => n + 1)}>Retry</button></p>;
  if (!call || call.action_id !== actionId) return <p role="status">Loading recorded pricing…</p>;
  const evidence = call.pricing_evidence;
  const cost = countedCost(call);
  const refused = call.error_detail?.startsWith("blocked:");
  const anthropic = evidence?.convention === "anthropic";
  const usage = evidence?.usage ?? {
    input: call.tokens_in, output: call.tokens_out,
    cache_read: call.cache_read_tokens, cache_write: call.cache_write_tokens,
    cache_write_1h: null, reasoning: null,
  };
  const rates = evidence?.rates;
  const chargedWrites = rates?.cache_write ? usage.cache_write ?? 0 : 0;
  const quantities = {
    ...usage,
    input: !rates || usage.input == null || anthropic ? usage.input
      : Math.max(0, usage.input - (usage.cache_read ?? 0) - chargedWrites),
    cache_write: !rates || usage.cache_write == null ? usage.cache_write
      : Math.max(0, usage.cache_write - (usage.cache_write_1h ?? 0)),
  };
  return <section className="pricing-evidence" aria-label="Recorded usage and pricing">
    <div className="section-heading">
      <strong>{evidence?.model_id || call.model_id || "Unknown model"}</strong>
      <span>{isEstimate(call) ? "Estimate" : "Recorded cost"} <b className="mono">{cost == null ? fmtUsd(cost) : `$${exact(cost)}`}</b></span>
    </div>
    <div className="muted">Call <code>{actionId}</code>{call.provider && ` · ${call.provider}`}</div>
    {refused ? <p>The ledger refused this call before forwarding it. No provider usage was billed.</p> : <>
      {evidence?.source && <p>Pricing source <strong>{evidence.source.replace(/_/g, " ")}</strong>
        {evidence.pattern && <> · matched <code>{evidence.pattern}</code></>}</p>}
      {evidence?.reason && <p>{evidence.reason}</p>}
      {!evidence && <p>This record has no rate snapshot. Current prices cannot establish its historical rates.</p>}
      {evidence?.source === "recorded" && <p>Only the amount was recorded. The original rates are unavailable.</p>}
      {evidence?.source === "provider_reported" && <p>The provider supplied this amount directly.</p>}
      {evidence?.source === "missing_usage" && <p>Token usage was unavailable.</p>}
      {evidence?.source === "unpriced" && <p>No matching price was recorded for this model.</p>}
      {isEstimate(call) && <p>No cost was recorded. Budgets and spend totals count this call at the estimate,
        based on the request and the text that came back.</p>}
      {cost == null && <p>Unpriced calls are not counted in spend.</p>}
      <table className="grid">
        <thead><tr><th>Usage</th><th>Tokens</th><th>USD per 1M</th></tr></thead>
        <tbody>{categories.map(([key, label]) => <tr key={key}>
          <td>{key === "input" && !rates ? "Input" : key === "cache_write" && !rates ? "Cache writes" : label}</td>
          <td>{exact(quantities[key])}</td><td>{exact(evidence?.rates?.[key])}</td>
        </tr>)}</tbody>
      </table>
      <p className="muted">{usage.input == null ? "No input tokens were recorded." : `Recorded input ${exact(usage.input)} tokens.`} {rates && (anthropic
        ? "Cache reads and writes are separate from input."
        : "New input excludes cached reads and separately charged writes.")}
        {usage.cache_write_1h != null && ` The ${exact(usage.cache_write)} cache writes include ${exact(usage.cache_write_1h)} one-hour writes.`}
        {usage.reasoning != null && ` Output includes ${exact(usage.reasoning)} reasoning tokens.`}
        {" "}A dash means no value was recorded.</p>
      {evidence?.rates && <p className="muted">Each category is priced as tokens × rate ÷ 1,000,000.</p>}
    </>}
  </section>;
}
