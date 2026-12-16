import { useEffect, useRef, useState } from "react";
import { fmtUsd, get, post } from "../api";
import { Interval, range } from "./Confidence";

type Method = "judge" | "similarity";
type Decision = "pass" | "fail" | "omission" | "contradiction" | "uncertain";
type Target = { provider: string; host: string; models: Partial<Record<Method, string>> };
interface Receipt {
  method: Method | "human"; verdict?: Decision; cosine?: number; error?: string;
  reviewed_by: string; model?: string; cost_usd?: number | null; created_at: number;
}
interface Review {
  case: number; answer: string; rubric: string; can_edit: boolean; targets: Target[];
  expectation: { exact?: string; contains?: string; excludes?: string; expected_json?: object };
  reviews: Receipt[]; requests: number; cost_usd: number; unpriced: number;
  agreement: { model: string; provider: string; host: string; agreed: number; compared: number;
    uncertain: number; interval: Interval | null }[];
}
interface Preview {
  method: Method; provider: string; model: string; host: string;
  estimated_cost_usd: number | null; input_estimate: number; max_output: number; selection: string;
}

const labels: Record<Decision, string> = { pass: "Pass", fail: "Fail", omission: "Missing requirement",
  contradiction: "Contradiction", uncertain: "Uncertain" };

function Receipts({ data }: { data: Review }) {
  return <>
    {data.reviews.length > 0 && <div className="review-history">
      <h4>Saved reviews for this answer</h4>
      {data.reviews.slice().reverse().map((r, i) =>
        <div className="compare-title" key={r.created_at + "-" + i}>
          <span>{r.method === "human" ? "Human · " + r.reviewed_by : r.model + " · " + fmtUsd(r.cost_usd)}
            <small>{new Date(r.created_at * 1000).toLocaleString()}</small>
          </span>
          <strong>{r.error ?? (r.verdict ? labels[r.verdict] : "Cosine similarity " + r.cosine?.toFixed(3))}</strong>
        </div>)}
    </div>}
    {data.requests > 0 && <>
      <h4>Across this replay</h4>
      <p>{data.requests} review requests · {fmtUsd(data.cost_usd)} in known costs
        {data.unpriced > 0 && " · " + data.unpriced + " unpriced"}</p>
      {data.agreement.map(a => <p key={JSON.stringify([a.host, a.provider, a.model])}>
        <strong>{a.model} · {a.host}</strong><br />
        {a.compared ? "Human agreement " + a.agreed + " / " + a.compared : "No paired decisions yet"}
        {a.compared > a.agreed && <b className="compare-alert"> · {a.compared - a.agreed} disagreements</b>}
        {a.interval && " · 95% interval " + range(a.interval)}
        {a.uncertain > 0 && " · " + a.uncertain + " inconclusive"}
      </p>)}
      {data.agreement.length > 0 && <small>Uses the latest decisive human label and latest judge result per answer.
        Agreement on a few examples is weak evidence. Inspect disagreements before relying on a judge.</small>}
    </>}
  </>;
}

export default function AnswerReview({ jobId, actionId }: { jobId: string; actionId: string }) {
  const path = "/api/replay/jobs/" + encodeURIComponent(jobId) + "/reviews";
  const [data, setData] = useState<Review>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [method, setMethod] = useState<Method>("judge");
  const [provider, setProvider] = useState("");
  const [model, setModel] = useState("");
  const [preview, setPreview] = useState<Preview>();
  const [reload, setReload] = useState(0);
  const pending = useRef(false);
  useEffect(() => {
    const abort = new AbortController();
    get<Review>(path + "?action_id=" + encodeURIComponent(actionId), abort.signal)
      .then(result => {
        if (abort.signal.aborted) return;
        setData(result);
        if (!reload && result.targets.length === 1) {
          setProvider(result.targets[0].provider);
          setModel(result.targets[0].models.judge ?? "");
        }
      }).catch(e => {
        if (!abort.signal.aborted) setError("Could not load reviews. " + e.message);
      });
    return () => abort.abort();
  }, [path, actionId, reload]);

  function edit(next: Method, destination: string) {
    setPreview(undefined);
    setError("");
    setMethod(next);
    setProvider(destination);
    setModel(data?.targets.find(t => t.provider === destination)?.models[next] ?? "");
  }

  async function submit(operation: "human" | "preview" | "run", verdict?: Decision) {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setError("");
    setPreview(undefined);
    try {
      const body = operation === "human" ? { action_id: actionId, verdict }
        : { action_id: actionId, method, provider, model: model.trim(), selection: preview?.selection };
      const result = await post<Preview>(path + "/" + operation, body);
      if (operation === "preview") setPreview(result);
      else setReload(n => n + 1);
    } catch (e) {
      setError((e instanceof Error ? e.message : "Could not complete review.") +
        (operation === "run" ? " Check saved reviews before sending another request." : ""));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  const alert = error && <p className="replay-error" role="alert">{error}</p>;
  if (!data) return alert || <p role="status">Loading verified expectations…</p>;
  const rule = data.expectation;
  const canEmbed = !!(rule.exact || rule.contains) && data.targets.some(t => t.provider === "openai");
  const similarity = method === "similarity";
  return <section aria-label="Review answer meaning">
    <h4>Case {data.case} · Does the answer meet the verified expectation?</h4>
    {rule.exact && <p>Expected answer · {rule.exact}</p>}
    {rule.contains && <p>Required phrase · {rule.contains}</p>}
    {rule.excludes && <p>Forbidden phrase · {rule.excludes}</p>}
    {rule.expected_json && <p>Required fields · {JSON.stringify(rule.expected_json)}</p>}
    {data.rubric && <p>Rubric · {data.rubric}</p>}
    <div className="review-text">{data.answer}</div>
    <p>Review the answer before asking a model. These opinions cannot change verified checks or release decisions.</p>
    {data.can_edit && <fieldset disabled={busy}>
      <div className="compare-row">
        <button className="link-btn" onClick={() => submit("human", "pass")}>Mark pass</button>
        <button className="link-btn" onClick={() => submit("human", "fail")}>Mark fail</button>
        <small>Saved as your human review</small>
      </div>
      {data.targets.length ? <>
        <div className="compare-row">
          <label>Optional model review
            <select value={method} onChange={e => edit(e.target.value as Method,
              e.target.value === "similarity" ? "openai" : provider)}>
              <option value="judge">Judge against rubric</option>
              {canEmbed && <option value="similarity">Semantic similarity</option>}
            </select>
          </label>
          <label>Review destination
            <select value={provider} onChange={e => edit(method, e.target.value)}>
              <option value="">Choose a destination</option>
              {data.targets.filter(t => !similarity || t.provider === "openai").map(t =>
                <option value={t.provider} key={t.provider}>{t.provider} · {t.host}</option>)}
            </select>
          </label>
          <label>{similarity ? "Embedding model" : "Judge model"}
            <input value={model} onChange={e => { setPreview(undefined); setModel(e.target.value); setError(""); }}
              placeholder="Enter a model ID" />
          </label>
        </div>
        <p>{similarity ? "Compares the expected answer or phrase with this reply. Cosine ranges from −1 to 1. Similar wording can hide a wrong number." :
          "A judge checks the answer against the verified text or JSON criteria and rubric. It can make mistakes."}</p>
        {!preview ? <button className="compare-primary" disabled={!provider || !model.trim()}
          onClick={() => submit("preview")}>Review additional cost</button> :
          <div className="compare-confirm">
            <b>One request · {preview.model} · {preview.host}</b>
            <p>{preview.estimated_cost_usd == null ? "Price unknown" : "Estimated cost " + fmtUsd(preview.estimated_cost_usd)}
              {" "}· About {preview.input_estimate} input tokens{preview.max_output > 0 && " · Up to " + preview.max_output + " output tokens"}.
              Provider charges may vary.</p>
            <p>Sends {similarity ? "the expected text and answer" : "the text criteria, rubric and answer"} shown here.
              No conversation history or tools are sent.</p>
            <button className="compare-primary" onClick={() => submit("run")}>
              {similarity ? "Measure similarity" : "Run judge"}
            </button>
          </div>}
      </> : <p>Configure a replay destination to enable optional model reviews.</p>}
      {busy && <p role="status">Processing review…</p>}
    </fieldset>}
    {alert}
    <Receipts data={data} />
  </section>;
}
