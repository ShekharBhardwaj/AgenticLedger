import { Call } from "./api";

export const datasets = "/api/datasets";

export interface Revision {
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
    expected_json?: Record<string, unknown>;
    expected_tools?: string[];
  };
  verified_by?: string;
  verified_at?: number;
  verify?: boolean;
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
