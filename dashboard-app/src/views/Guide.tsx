import { ArrowUpRight, BookOpen, ListChecks, MessagesSquare, TrendingDown } from "lucide-react";
import { savingsUrl } from "../navigation";

export function NextSteps({ demo, guide = false }: { demo?: string; guide?: boolean }) {
  const steps = demo ? [
    { title: "Inspect a return", detail: "Why did 18 days become 2?", href: "#/traces/returns-4821", icon: MessagesSquare },
    { title: "Compare models", detail: "Test three support cases", href: "#/evaluations?id=" + encodeURIComponent(demo), icon: ListChecks },
    { title: "Estimate savings", detail: "Review the passing model", href: savingsUrl, icon: TrendingDown },
  ] : [
    { title: "Inspect a trace", detail: "Read messages and tool calls", href: "#/traces", icon: MessagesSquare },
    { title: "Test a model", detail: "Check answers on saved cases", href: "#/evaluations", icon: ListChecks },
    { title: "Estimate savings", detail: "Find models that pass your checks", href: savingsUrl, icon: TrendingDown },
  ];
  return <section className="next-steps">
    <div className="workspace-heading">
      <h3>{demo ? "Can a cheaper model handle support?" : "Explore the ledger"}</h3>
      {!guide && <a href="#/guide"><BookOpen size={15} aria-hidden />{demo ? "Walkthrough" : "Dashboard guide"}</a>}
    </div>
    <div className="task-links">
      {steps.map(({ title, detail, href, icon: Icon }, index) => <a key={href} href={href}>
        <Icon size={18} aria-hidden />
        <span><strong>{demo && `${index + 1}. `}{title}</strong><small>{detail}</small></span>
        <ArrowUpRight size={15} aria-hidden />
      </a>)}
    </div>
  </section>;
}

export default function Guide({ demo }: { demo?: string }) {
  return <div className="reports">
    <article className="dashboard-guide">
      <a href="#/runs">← Run overview</a>
      <h2 className="page-title">Dashboard guide</h2>
      {demo ? <p>Try to cut support costs in half while answering every question correctly. This demo simulates model replies and prices. Open a step and use Back to return here.</p>
        : <p>A call is one request to a model. A trace groups calls in a conversation. A run groups work under a run ID and can span several traces.</p>}
      <NextSteps demo={demo} guide />
      {demo ? <ol>
        <li><b>Inspect a return.</b> Choose <b>Compare models</b> and look at the saved demo-fast reply. The customer has 30 days to return an item delivered 12 days ago. The correct answer is 18 days. Choose <b>Check against original</b> to see what changed.</li>
        <li><b>Compare models.</b> In Support desk, expand <b>Replay dataset</b>. If a report is open, choose <b>Compare another model</b>. Choose <b>+ Add model</b> and select demo-fast and demo-balanced. Choose <b>Review cost</b>, then <b>Run 2 models</b>. Look for 18 days, Friday and an $89 refund. The $6 shipping fee stays with the seller.</li>
        <li><b>Estimate savings.</b> Wait for both reports to finish, then open Savings and find Support desk. Only demo-balanced passes all three checks, saving 60%. Expand <b>Estimate monthly savings</b> and enter a monthly volume to estimate a small trial. Three examples are too few to justify switching all traffic.</li>
      </ol> : <>
        <h3>Record your first conversation</h3>
        <p>Point your client at this proxy and send a normal request. Use <code>{location.origin}/v1</code> for OpenAI or <code>{location.origin}</code> for Anthropic. Provider charges can apply. Look in <a href="#/traces">Traces</a> first. To group work in Runs, also send the <code>x-agenticledger-run-id</code> header.</p>
        <h3>Decide whether to switch models</h3>
        <p>Open a trace with captured messages. Choose <b>Compare models</b> for one conversation or <b>Add to dataset</b> for repeatable tests. Verify the answers against trusted records. Review cost and data sharing before sending recorded inputs to another model.</p>
      </>}
      <h3>Which checks should I use?</h3>
      <p>Start with a saved comparison. Matching the original tells you what changed. To judge correctness, use the facts you know. For a delivery reply, check the phrase “Friday”. For a structured response, enter <code>{'{"status":"delivered"}'}</code> in the JSON field. Leave unrelated fields empty. Require tools only when the task needs them.</p>
      <h3>Where do I find more?</h3>
      <p><a href="#/reports">Reports</a> shows recorded spending. <a href={savingsUrl}>Savings</a> estimates potential reductions. Admins can review <a href="#/settings/agents">agent permissions</a>, <a href="#/settings/governance">approvals</a> and <a href="#/settings/gateway">routing</a> in Settings.</p>
      <p>Use ⌘K or Ctrl K to find pages, traces and calls. Try <code>agent:support</code> or search for “approvals”.</p>
    </article>
  </div>;
}
