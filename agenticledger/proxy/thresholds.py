"""Deterministic acceptance criteria for a single stored replay."""
import math
from decimal import Decimal

_PERCENTAGES = ("min_success_pct", "min_quality_pct", "min_tool_accuracy_pct", "min_savings_pct")
_METRICS = ("min_steps", *_PERCENTAGES, "max_p95_latency_ms", "max_cost_per_pass_usd")


def validate_thresholds(thresholds):
    if not isinstance(thresholds, dict) or thresholds.keys() - set(_METRICS):
        raise ValueError("Supply an object with supported evaluation thresholds.")
    for key, value in thresholds.items():
        if type(value) not in (int, float) or not 0 <= value <= 1e12:
            raise ValueError(f"{key} must be a finite, nonnegative number up to 1 trillion.")
        if key in _PERCENTAGES and value > 100:
            raise ValueError(f"{key} must be between 0 and 100.")
        if key == "min_steps" and (type(value) is not int or value < 1):
            raise ValueError("min_steps must be a positive integer.")


def p95_latency(calls):
    """Nearest rank over all selected calls. Missing observations invalidate the metric."""
    values = [call.get("latency_ms") for call in calls]
    if not values or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
        return None
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def _ratio(numerator, denominator):
    if numerator is None or not denominator:
        return None
    return Decimal(str(numerator)) / Decimal(str(denominator))


def assess_thresholds(result, thresholds, *, complete):
    """Report all outcomes. Never round percentages before deciding on a boundary."""
    steps = result["evaluated"]
    savings = _ratio(result["savings_usd"], result["original_cost_usd"])
    values = {
        "min_steps": steps,
        "min_success_pct": _ratio(100 * result["replay_passed"], steps),
        "min_quality_pct": _ratio(100 * result["replay_checks_passed"], result["checks_evaluated"]),
        "min_tool_accuracy_pct": _ratio(100 * result["replay_tools_correct"], result["tools_evaluated"]),
        "min_savings_pct": savings * 100 if savings is not None else None,
        "max_p95_latency_ms": result["replay_p95_latency_ms"],
        "max_cost_per_pass_usd": _ratio(result["replay_cost_usd"], result["replay_passed"]),
    }
    outcomes = []
    for key in _METRICS:
        if key not in thresholds:
            continue
        actual = values[key]
        minimum = key.startswith("min_")
        target = Decimal(str(thresholds[key]))
        if actual is None:
            status = "unavailable"
        else:
            value = Decimal(str(actual))
            passed = value >= target if minimum else value <= target
            status = "pass" if passed else "fail"
        outcomes.append({"metric": key, "operator": ">=" if minimum else "<=",
                         "target": thresholds[key], "actual": float(actual) if actual is not None else None,
                         "status": status})
    statuses = {row["status"] for row in outcomes}
    if not outcomes:
        decision = "not_configured"
    elif not complete:
        decision = "insufficient"
    elif "fail" in statuses:
        decision = "fail"
    elif "unavailable" in statuses:
        decision = "insufficient"
    else:
        decision = "pass"
    return {"status": decision, "results": outcomes}
