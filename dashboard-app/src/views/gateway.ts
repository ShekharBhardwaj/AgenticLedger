export interface Rule {
  provider: string;
  model: string;
  targets: Record<string, number>;
  tools?: boolean;
  max_bytes?: number;
  fallbacks?: string[];
  semantic_cache?: boolean;
}

export interface Traffic {
  rule: Rule;
  attempts: Record<string, number>;
  stats: Partial<Record<"requests" | "fallbacks" | "hits" | "misses" | "embedding_errors", number>>;
}

export interface Report {
  routes: Traffic[];
  version: number;
  startup: boolean;
  cache_enabled: boolean;
  entries: number;
  demo: boolean;
  automatic: boolean;
  ingest_required: boolean;
  audit_enabled: boolean;
  budget_daily: number | null;
  budget_action: string;
  policy: Record<string, string[]>;
}

export const providerName = (id: string) => id === "openai" ? "OpenAI" : "Anthropic";

export function condition(rule: Rule) {
  const tools = rule.tools == null ? "Any request" : rule.tools ? "With tools" : "Without tools";
  return tools + (rule.max_bytes ? " · Up to " + rule.max_bytes.toLocaleString() + " bytes" : "");
}

export function share(weight: number, total: number) {
  const value = 100 * weight / total;
  return value > 0 && value < 0.01 ? "<0.01%" : Number(value.toFixed(2)) + "%";
}

export function describe(rule: Rule) {
  const total = Object.values(rule.targets).reduce((sum, value) => sum + value, 0);
  const split = Object.entries(rule.targets).map(([name, weight]) => name + " " + share(weight, total));
  return [providerName(rule.provider), rule.model, condition(rule), split.join(", "),
    rule.fallbacks?.length && "Fallback → " + rule.fallbacks.join(" → "),
    rule.semantic_cache && "Semantic cache"].filter(Boolean).join(" · ");
}
