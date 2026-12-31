import { Bell, History, Home, KeyRound, Route, ShieldCheck, SlidersHorizontal, Users, Wrench } from "lucide-react";

export const savingsUrl = "#/evaluations?view=savings";

export const settingsTopics = [
  { path: "", name: "Overview", icon: Home, hint: "Appearance, deployment checklist, usage and billing" },
  { path: "/agents", name: "Agent permissions", icon: Users, hint: "Review credentials, tools and handoffs for each agent." },
  { path: "/people", name: "People and keys", icon: KeyRound, hint: "Make keys for your own agents, and see who has access." },
  { path: "/governance", name: "Governance", icon: ShieldCheck, hint: "Review policies, approvals, shared budgets and audit exports." },
  { path: "/gateway", name: "Gateway", icon: Route, hint: "Inspect model routing, weights and fallback rules." },
  { path: "/config", name: "Configuration", icon: SlidersHorizontal, hint: "Find proxy settings, change values and update prices." },
  { path: "/notifications", name: "Notifications", icon: Bell, hint: "Check alert delivery and send a test notification." },
  { path: "/audit", name: "Audit trail", icon: History, hint: "Find changes by action, actor or target." },
  { path: "/maintenance", name: "Maintenance", icon: Wrench, hint: "Detect missing framework names on earlier calls." },
].map(topic => ({ ...topic, href: topic.path === "/gateway" ? "#/gateway" : "#/settings" + topic.path }));
