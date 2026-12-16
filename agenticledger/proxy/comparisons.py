"""Compare dataset replays without persisting additional inputs, outputs or grades."""
from fastapi import HTTPException

from .bulk_replay import review_key


def valid_text(value, limit=512):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        return False
    try:
        value.encode()
    except UnicodeError:
        return False
    return True


async def payload(request, field):
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        raise HTTPException(400, "Expected a JSON object.") from None
    if (not isinstance(data, dict) or not isinstance(data.get(field), list)
            or not 2 <= len(data[field]) <= 4):
        raise HTTPException(400, "Choose two to four models.")
    if not valid_text(data.get("dataset_id")) or not data["dataset_id"].strip():
        raise HTTPException(400, "Choose a dataset.")
    return data


async def plan(request, principal, data, generation, dataset_plan):
    dataset_id, version = data.get("dataset_id"), data.get("version")
    candidates, keys = [], []
    steps = None
    for target in data["candidates"]:
        if not isinstance(target, dict):
            raise HTTPException(400, "Choose a model and destination for each candidate.")
        model, provider = target.get("model"), target.get("provider", "")
        if not valid_text(model) or not model.strip() or not valid_text(provider, 128):
            raise HTTPException(400, "Invalid model or destination.")
        model = model.strip()
        calls, info = await dataset_plan(request, principal, dataset_id, version, model, provider)
        if info["blocked"]:
            raise HTTPException(409, f"{model} · {info['blocked']}")
        if any(c["model"] == model and c["provider"] == info["provider"] for c in candidates):
            raise HTTPException(400, "Choose distinct models or destinations.")
        if steps is not None and calls != steps:
            raise HTTPException(409, "Source calls changed. Review costs again.")
        steps = calls
        candidates.append(dict(model=model, provider=info["provider"], estimated_cost_usd=info["estimated_cost_usd"]))
        keys.append(review_key(principal, info, model, calls, generation))

    costs = [c["estimated_cost_usd"] for c in candidates]
    review = dict(dataset_id=dataset_id, version=version, candidates=candidates, eligible=len(steps),
                  total=info["total"], skipped=info["skipped"], requests=len(steps) * len(candidates),
                  estimated_cost_usd=None if None in costs else round(sum(costs), 8))
    return steps, review, tuple(keys)


def summarize(job, *, completed=None):
    """Withhold partial scores and costs so missing calls can't look like savings."""
    row = {k: job[k] for k in ("job_id", "model", "provider", "status", "done", "total")}
    row["total"] = job.get("initial_total") or job["total"]
    row["cancel_requested"] = job.get("cancel_requested", False)
    row["metrics"] = None
    row["original"] = None
    if job["status"] != "done":
        return row
    evaluation = job.get("evaluation")
    row["reason"] = job.get("evaluation_error") or "Some calls failed, were cancelled or are no longer available."
    row["completed"] = job["report"]["replayed"] if completed is None else completed
    if not evaluation or evaluation["evaluated"] != row["total"]:
        return row
    fields = ("passed", "quality", "tool_accuracy", "cost_usd", "cost_per_pass_usd", "p95_latency_ms")
    row["original"] = {key: evaluation["original_" + key] for key in fields}
    row["metrics"] = {key: evaluation["replay_" + key] for key in fields}
    row["metrics"].update({key: evaluation[key] for key in (
        "savings_usd", "recommendation", "regressions", "improvements")})
    row["metrics"]["thresholds"] = evaluation["thresholds"]["status"]
    row["confidence"] = evaluation["confidence"]
    row["reason"] = evaluation["reason"]
    return row


def results(rows):
    """Only compare complete, priced trials meeting the existing evaluation criteria."""
    if len({(row["provider"], row["model"]) for row in rows}) != len(rows):
        raise HTTPException(400, "Select one replay per model and destination.")
    original = None
    for row in rows:
        baseline = row.pop("original")
        if baseline is not None:
            if original is not None and baseline != original:
                raise HTTPException(409, "Original measurements changed. Refresh the comparison.")
            original = baseline
    running = any(row["status"] != "done" for row in rows)
    trials = [r for r in rows if r["metrics"] and r["metrics"]["recommendation"] == "trial"]
    best = []
    if not running and trials:
        lowest = min(r["metrics"]["cost_per_pass_usd"] for r in trials)
        best = [r["job_id"] for r in trials if r["metrics"]["cost_per_pass_usd"] == lowest]
    return dict(status="running" if running else "done", original=original, candidates=rows,
                best_job_ids=best)
