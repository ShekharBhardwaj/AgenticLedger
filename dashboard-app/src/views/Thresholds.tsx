import { Thresholds } from "../datasets";
import "./thresholds.css";

const metrics = {
  min_success_pct: ["Step success", "%", "Steps that pass every required check."],
  min_quality_pct: ["Checks passed", "%", "Individual checks across all evaluated steps."],
  min_tool_accuracy_pct: ["Tool selection accuracy", "%", "Measured only on steps with tool checks."],
  min_savings_pct: ["Cost savings", "%", "Relative to the original cost on these steps."],
  max_p95_latency_ms: ["P95 latency", "ms", "At least 95% of evaluated calls must finish within this time."],
  max_cost_per_pass_usd: ["Cost per passed step", "USD", "All evaluated costs divided by successful steps."],
  min_steps: ["Evaluated steps", "", "Minimum sample for this replay."],
} as const;

type Key = keyof typeof metrics;
const keys = Object.keys(metrics) as Key[];

export interface ThresholdReport {
  status: "not_configured" | "pass" | "fail" | "insufficient";
  results: {
    metric: Key; operator: ">=" | "<="; target: number; actual: number | null;
    status: "pass" | "fail" | "unavailable";
  }[];
}

function display(key: Key, value: number) {
  const unit = metrics[key][1];
  if (unit === "USD") return "$" + value;
  return String(Number(value.toFixed(6))) + (unit === "ms" ? " ms" : unit);
}

function target(key: Key, value: number) {
  return (key.startsWith("min_") ? "≥ " : "≤ ") + display(key, value);
}

export function thresholdValues(fields: FormData) {
  const values: Thresholds = {};
  for (const key of keys) {
    const raw = fields.get(key);
    if (raw) values[key] = Number(raw);
  }
  return values;
}

export function ThresholdSummary({ values }: { values?: Thresholds }) {
  if (!values || !Object.keys(values).length) return null;
  return <div className="threshold-summary">
    {keys.map(key => values[key] != null && <span key={key}>{metrics[key][0]} {target(key, values[key])}</span>)}
  </div>;
}

export function ThresholdFields({ values }: { values?: Thresholds }) {
  return <>
    <p>Set only the limits that matter. Leave the others empty. A trial also requires every step to pass at lower total cost.</p>
    <div className="threshold-fields">
      {keys.map(key => {
        const [name, unit, help] = metrics[key];
        const label = (key.startsWith("min_") ? "Minimum " : "Maximum ") + name.toLowerCase() + (unit && " (" + unit + ")");
        return <label key={key}>{label}
          <input type="number" name={key} defaultValue={values?.[key]} placeholder="No limit"
            min={key === "min_steps" ? 1 : 0} max={unit === "%" ? 100 : 1e12} step={key === "min_steps" ? 1 : "any"} />
          <small>{help}</small>
        </label>;
      })}
    </div>
  </>;
}

const resultTitle = { pass: "All thresholds met", fail: "Thresholds missed", insufficient: "Thresholds inconclusive" };
const statusLabel = { pass: "Pass", fail: "Fail", unavailable: "Unavailable" };

export function ThresholdResults({ report }: { report: ThresholdReport }) {
  if (!report || report.status === "not_configured") return null;
  return <section className="threshold-results" aria-label="Replay thresholds">
    <h4>{resultTitle[report.status]}</h4>
    <div className="eval-table">
      <table className="grid"><thead><tr><th>Replay metric</th><th>Target</th><th>Actual</th><th>Result</th></tr></thead>
        <tbody>{report.results.map(row => <tr key={row.metric}>
          <th>{metrics[row.metric][0]}</th><td>{target(row.metric, row.target)}</td>
          <td>{row.actual == null ? "—" : display(row.metric, row.actual)}</td>
          <td data-status={row.status}>{statusLabel[row.status]}</td>
        </tr>)}</tbody>
      </table>
    </div>
    {report.status === "insufficient" && <p>Check for missing measurements, incomplete responses or steps without a positive expectation.</p>}
  </section>;
}
