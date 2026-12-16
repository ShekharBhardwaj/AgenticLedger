"""Read-only cost opportunities on the latest visible evaluation datasets."""
from . import comparisons
from .evaluation import evaluate_replay


async def _candidate(store, job, live, originals, rules):
    total = job["initial_total"]
    if live and live["status"] == "running":
        return comparisons.summarize(live)
    copies = await store.optimization_results(job)
    snapshot = dict(job, status="done", done=job["total"])
    if total == job["total"] == len(originals) and copies.keys() == originals.keys():
        pairs = {key: (originals[key], copies[key]) for key in originals}
        snapshot["evaluation"] = evaluate_replay(pairs, total, rules)
    return comparisons.summarize(snapshot, completed=len(copies))


async def _opportunity(store, header, jobs, live):
    row = {key: header[key] for key in ("dataset_id", "version", "name", "project", "original_count")}
    row.update(original=None, candidates=[], best_job_ids=[], savings_usd=None, savings_pct=None,
               source_models=[], cases=None, status="unavailable")
    if header["case_count"] != header["original_count"]:
        return dict(row, reason="Source calls expired. Save a new version with the remaining cases.")
    if not jobs:
        return dict(row, reason="Verify linked cases and replay this version with another model to measure savings.")
    dataset_id, version = header["dataset_id"], header["version"]
    cases = await store.dataset_cases(dataset_id, version)
    checks = {c["action_id"]: dict(c["checks"], action_id=c["action_id"]) for c in cases
              if c.get("verified_by") and c.get("action_id")}
    row["cases"] = len(checks)
    if len(cases) != header["original_count"]:
        return dict(row, reason="Source calls expired. Save a new version with the remaining cases.")
    if any(c.get("critical") and c.get("action_id") not in checks for c in cases):
        return dict(row, reason="Link and verify all critical cases before considering a trial.")
    if not checks:
        return dict(row, reason="Verify a case linked to a captured call, then replay the dataset.")

    originals = await store.regression_originals(dataset_id, version)
    if originals.keys() != checks.keys():
        return dict(row, reason="Source calls changed. Refresh the report.")
    row["source_models"] = sorted({f"{c['provider']} / {c['model_id']}" for c in originals.values()})
    rules = {"checks": list(checks.values()), "thresholds": header["thresholds"]}
    candidates = []
    for job in jobs.values():
        candidate = await _candidate(store, job, live.get(job["job_id"]), originals, rules)
        candidate["started_at"] = job["started_at"]
        candidates.append(candidate)
    row.update(comparisons.results(candidates))
    if row["status"] == "running":
        return dict(row, reason="A replay is in progress. Refresh after it finishes.")
    if not row["best_job_ids"]:
        return dict(row, status="review", reason="No model qualifies for a lower-cost trial.")
    # Tied winners passed the same cases at the same cost. Count the opportunity once.
    winner = next(c for c in candidates if c["job_id"] in row["best_job_ids"])
    savings = winner["metrics"]["savings_usd"]
    return dict(row, status="trial", savings_usd=savings, savings_pct=100 * savings / row["original"]["cost_usd"])


async def opportunities(store, headers, latest, live):
    """Rank by measured sample savings. Datasets can overlap, so never sum their savings."""
    rows = [await _opportunity(store, h, latest[h["dataset_id"]], live) for h in headers]
    return sorted(rows, key=lambda r: (-(r["savings_usd"] or 0), not r["candidates"], r["name"]))
