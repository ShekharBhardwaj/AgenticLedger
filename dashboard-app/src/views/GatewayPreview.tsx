import { useState } from "react";
import { describe, Rule } from "./gateway";

export default function TryRoute({ rules }: { rules: Rule[] }) {
  const [model, setModel] = useState(rules[0]?.model ?? "");
  const [format, setFormat] = useState(rules[0]?.provider ?? "openai");
  const [bytes, setBytes] = useState("512");
  const [tools, setTools] = useState(true);
  const match = rules.findIndex(r => r.provider === format && r.model === model.trim()
    && (r.tools === undefined || r.tools === tools) && (r.max_bytes == null || r.max_bytes >= Number(bytes)));
  return <div className="gw-box gw-test">
    <h4>Which rule would handle this request?</h4>
    <p>Change the inputs to preview routing. No model call, policy check or charge.</p>
    <div className="gw-grid">
      <label>Provider format<select value={format} onChange={e => setFormat(e.target.value)}>
        <option value="openai">OpenAI</option><option value="anthropic">Anthropic</option>
      </select></label>
      <label>Requested model<input value={model} list="gw-aliases" onChange={e => setModel(e.target.value)} /></label>
      <datalist id="gw-aliases">{Array.from(new Set(rules.filter(r => r.provider === format).map(r => r.model)))
        .map(alias => <option key={alias}>{alias}</option>)}</datalist>
      <label>Request bytes<input type="number" min="1" value={bytes} onChange={e => setBytes(e.target.value)} /></label>
      <label className="gw-inline"><input type="checkbox" checked={tools} onChange={e => setTools(e.target.checked)} />Includes tools</label>
    </div>
    <output>{!model.trim() || !Number.isSafeInteger(Number(bytes)) || Number(bytes) <= 0 ?
      "Enter a model and a positive whole number of bytes." : match < 0 ?
        "No matching rule. The requested model passes through unchanged." :
        `Rule ${match + 1} · ${describe(rules[match])}`}</output>
  </div>;
}
