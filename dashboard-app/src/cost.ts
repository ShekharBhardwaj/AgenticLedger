import type { Call } from "./api";
import { fmtUsd } from "./api";

export interface CostGroup {
  call_count: number;
  unpriced_calls?: number;
  cost_usd?: number | null;
  total_cost_usd?: number | null;
}

// A group with no known prices can have a zero subtotal in an older
// ledger. A known zero is different, including a local refusal.
export function amount(row: CostGroup): number | null {
  if (row.call_count > 0 && (row.unpriced_calls ?? 0) >= row.call_count) return null;
  return row.total_cost_usd ?? row.cost_usd ?? null;
}

export function costLabel(row: CostGroup): string {
  return costText(amount(row), row.unpriced_calls);
}

export function costText(value: number | null, unpriced?: number): string {
  return fmtUsd(value) + (value != null && unpriced ? ` + ${unpriced} unpriced` : "");
}

export function sumGroups(rows: CostGroup[]): CostGroup {
  let cost_usd = 0, unpriced_calls = 0, call_count = 0;
  for (const row of rows) {
    const value = amount(row);
    cost_usd += value ?? 0;
    call_count += row.call_count;
    unpriced_calls += value == null ? row.call_count : row.unpriced_calls ?? 0;
  }
  return { cost_usd, unpriced_calls, call_count };
}

interface CostRecord {
  cost_usd: number | null;
  wall?: boolean;
  blocked?: boolean;
  status?: string;
  error_detail?: string | null;
}

export function recordedCost(call: CostRecord) {
  const refused = call.wall || call.blocked || call.status === "blocked" || call.error_detail?.startsWith("blocked:");
  return call.cost_usd ?? (refused ? 0 : null);
}

export function summarizeCost(calls: CostRecord[]) {
  let subtotal = 0, unpriced = 0;
  for (const call of calls) {
    const cost = recordedCost(call);
    if (cost == null) unpriced++;
    else subtotal += cost;
  }
  return { cost: unpriced === calls.length ? null : subtotal, unpriced };
}

// Anthropic and Bedrock report cache traffic outside input tokens.
// For OpenAI-compatible calls the prompt already includes cached tokens.
export function promptTokens(call: Call) {
  const separate = call.provider === "anthropic" || call.provider === "bedrock";
  const extra = separate ? (call.cache_read_tokens ?? 0) + (call.cache_write_tokens ?? 0) : 0;
  return call.tokens_in == null && !extra ? null : (call.tokens_in ?? 0) + extra;
}
