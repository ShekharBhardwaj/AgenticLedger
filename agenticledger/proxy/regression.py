"""Release checks on retained replays or transient test outputs. No model dispatch."""
from fastapi import HTTPException

from .comparisons import valid_text
from .evaluation import evaluate_replay

_METRICS = ("passed", "success_rate", "quality", "tool_accuracy", "cost_usd",
            "cost_per_pass_usd", "p95_latency_ms")


def _outputs(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 1000:
        raise HTTPException(400, "Supply one output per verified linked case.")
    outputs = {}
    allowed = {"action_id", "content", "tool_calls", "complete", "latency_ms", "cost_usd"}
    for item in items:
        if not isinstance(item, dict) or item.keys() - allowed:
            raise HTTPException(400, "Invalid output fields.")
        key = item.get("action_id")
        if not valid_text(key) or not key or key in outputs:
            raise HTTPException(400, "Each output needs a unique action_id.")
        if type(item.get("complete")) is not bool:
            raise HTTPException(400, "Declare complete as true or false on each output.")
        if item.get("content") is not None and not isinstance(item["content"], str):
            raise HTTPException(400, "Output content must be text.")
        tools = item.get("tool_calls", [])
        if not isinstance(tools, list) or not all(isinstance(t, dict) and valid_text(t.get("name"))
                                                  and t["name"].strip() for t in tools):
            raise HTTPException(400, "Supply tool_calls as a list of named tools.")
        if item["complete"] and not (tools or (item.get("content") or "").strip()):
            raise HTTPException(400, "A completed output needs an answer or tool calls.")
        for field in ("cost_usd", "latency_ms"):
            value = item.get(field)
            if value is not None and (type(value) not in (float, int) or not 0 <= value <= 1e12):
                raise HTTPException(400, "Cost and latency must be finite nonnegative measurements.")
        outputs[key] = dict(item, stop_reason="stop" if item["complete"] else "incomplete")
    return outputs


def grade(data, originals, candidate, baseline=None):
    """Keep threshold savings relative to the captured original, even for a saved baseline."""
    cases = [(i, c) for i, c in enumerate(data["cases"], 1) if c.get("action_id") and c.get("verified_by")]
    if not cases or any(c.get("critical") and not (c.get("action_id") and c.get("verified_by"))
                        for c in data["cases"]):
        raise HTTPException(409, "Verify linked cases including every critical case before checking a release.")
    ids = [c["action_id"] for _, c in cases]
    previous = originals if baseline is None else baseline
    expected = set(ids)
    if any(expected != calls.keys() for calls in (originals, previous, candidate)):
        raise HTTPException(409, "Missing or unexpected calls. Supply the full verified case set for this version.")
    rules = {"checks": [dict(c["checks"], action_id=c["action_id"]) for _, c in cases],
             "thresholds": data["thresholds"]}
    result = evaluate_replay({k: (originals[k], candidate[k]) for k in ids}, len(ids), rules)
    thresholds = result["thresholds"]
    if baseline is not None:
        result = evaluate_replay({k: (previous[k], candidate[k]) for k in ids}, len(ids),
                                 {"checks": rules["checks"]})
    failures, incomplete, regressions, critical = [], 0, 0, 0
    for (number, case), step in zip(cases, result["steps"], strict=True):
        missing = not step["original_complete"] or not step["replay_complete"]
        incomplete += int(missing)
        failed = [c["kind"] for c in step["checks"] if not c["replay"]]
        lost = [c["kind"] for c in step["checks"] if c["original"] and not c["replay"]]
        if failed or missing:
            is_critical = bool(case.get("critical") and failed)
            regressions += bool(lost)
            critical += is_critical
            failures.append(dict(case=number, critical=is_critical, failed=failed, newly_failed=lost,
                                 incomplete=missing))

    reasons = []
    if incomplete:
        reasons.append("Incomplete responses")
    if regressions:
        reasons.append("Previously passing checks failed")
    if critical:
        reasons.append("Critical cases failed")
    if not result["replay_passed"] or (result["replay_passed"] < len(ids)
                                       and "min_success_pct" not in data["thresholds"]):
        reasons.append("Required case success was not met")
    if thresholds["status"] not in ("not_configured", "pass"):
        reasons.append("Thresholds missed or unavailable")
    metrics = {name: {metric: result[prefix + "_" + metric] for metric in _METRICS}
               for name, prefix in (("previous", "original"), ("current", "replay"))}
    return dict(status="block" if reasons else "pass", evaluated=len(ids), excluded=len(data["cases"]) - len(ids),
                regressions=regressions, improvements=result["improvements"], critical_failures=critical,
                thresholds=thresholds, reasons=reasons, failures=failures,
                confidence=result["confidence"], **metrics)


async def check(request, body, read_dataset, read_replay):
    did, version = body.get("dataset_id"), body.get("version")
    if (not valid_text(did) or not did.strip() or type(version) is not int or version < 1
            or body.keys() - {"dataset_id", "version", "candidate_job_id", "baseline_job_id", "outputs"}
            or ("candidate_job_id" in body) == ("outputs" in body)):
        raise HTTPException(400, "Pin a dataset version and choose either a candidate job or test outputs.")
    for field in ("baseline_job_id", "candidate_job_id"):
        if field in body and (not valid_text(body[field]) or not body[field] or body[field].startswith("db:")):
            raise HTTPException(400, "Choose a saved dataset replay.")
    if "baseline_job_id" in body and body.get("candidate_job_id") == body["baseline_job_id"]:
        raise HTTPException(400, "Choose different baseline and candidate jobs.")
    data = await read_dataset(request, did, version)
    if len(data["cases"]) != data["original_count"]:
        raise HTTPException(409, "Source calls expired. Save a new version before checking a release.")

    async def saved(job_id):
        pairs = {}
        job = await read_replay(job_id, request, pairs=pairs)
        if job["scope"] != "dataset" or job["ref_id"] != did or job["dataset_version"] != version:
            raise HTTPException(400, "Select dataset jobs from the pinned version.")
        if job["initial_total"] != len(pairs):
            raise HTTPException(409, "The saved replay has missing, failed or cancelled calls.")
        return {k: pair[1] for k, pair in pairs.items()}

    candidate = _outputs(body["outputs"]) if "outputs" in body else await saved(body["candidate_job_id"])
    baseline = await saved(body["baseline_job_id"]) if "baseline_job_id" in body else None
    originals = await request.app.state.store.regression_originals(did, version)
    report = grade(data, originals, candidate, baseline)
    return dict(report, dataset_id=did, version=version, candidate_job_id=body.get("candidate_job_id"),
                baseline_job_id=body.get("baseline_job_id"))
