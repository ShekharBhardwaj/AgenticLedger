export interface Interval { low: number; high: number }
export interface Confidence {
  cases: number; original: Interval; replay: Interval;
  gains: number; losses: number; paired_p_value: number | null;
}

export const range = (value: Interval) =>
  Number((value.low * 100).toFixed(1)) + "%–" + Number((value.high * 100).toFixed(1)) + "%";

export default function ConfidenceSummary({ value, baseline = "Original", metric = "success" }: {
  value?: Confidence | null; baseline?: string; metric?: string;
}) {
  if (!value) return null;
  const p = value.paired_p_value;
  return <details className="confidence">
    <summary>95% confidence interval for {metric} · {range(value.replay)}</summary>
    <p>{baseline} {range(value.original)} · Candidate {range(value.replay)} · {value.cases} paired cases</p>
    <p>{value.gains} gained · {value.losses} lost. {p == null ? "No paired test available." :
      "Exact two-sided McNemar test, p " + (p < .001 ? "< 0.001" : "= " + Number(p.toFixed(3))) + "."}</p>
    <small>Wilson intervals assume independent, representative cases. Related steps can make them too narrow.
      A wide interval signals uncertainty. A large p-value does not establish equivalence.
      Comparisons are exploratory and unadjusted for testing multiple models.</small>
  </details>;
}
