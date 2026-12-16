import { Call } from "./api";

export const datasets = "/api/datasets";

export type Thresholds = Partial<Record<"min_steps" | "min_success_pct" | "min_quality_pct"
  | "min_tool_accuracy_pct" | "min_savings_pct" | "max_p95_latency_ms" | "max_cost_per_pass_usd", number>>;

export interface Revision {
  thresholds?: Thresholds;
  dataset_id: string;
  version: number;
  name: string;
  tags: string[];
  project: string | null;
  case_count: number;
  original_count: number;
  verified_count: number;
  created_at: number;
  created_by: string;
}

export interface Catalog {
  datasets: Revision[];
  can_edit: boolean;
  projects: string[] | null;
}

export interface Example {
  case_id: string;
  action_id?: string;
  input?: string;
  source: string;
  note: string;
  checks: {
    exact?: string;
    contains?: string;
    excludes?: string;
    expected_arguments?: Record<string, unknown>[];
    expected_json?: Record<string, unknown>;
    expected_tools?: string[];
  };
  verified_by?: string;
  verified_at?: number;
  verify?: boolean;
  critical?: boolean;
  rubric?: string;
}

export interface Dataset extends Revision {
  versions: Revision[];
  cases: Example[];
}

export function eligible(call: Call) {
  return call.framework !== "replay" && ["openai", "anthropic"].includes(call.provider)
    && call.stop_reason !== "count_tokens" && Array.isArray(call.messages) && call.messages.length > 0;
}

export function promptText(call: Call) {
  const messages = Array.isArray(call.messages) ? call.messages : [];
  const content = messages.slice().reverse().find(m => m.role === "user")?.content;
  if (typeof content === "string") return content;
  if (Array.isArray(content)) return content.map(c => c?.text ?? "[attachment]").join(" ");
  return "Open the source trace for context.";
}
