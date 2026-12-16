"""Offline replay comparisons. User criteria are request-local and never executed."""

import json
import math
import re
from collections import Counter
from typing import Optional

from .confidence import confidence
from .stream import is_stream_error
from .thresholds import assess_thresholds, p95_latency, validate_thresholds


def _tool_calls(calls):
    for item in calls or ():
        if isinstance(item, dict):
            tool = item.get("function") or item
            if isinstance(tool, dict) and isinstance(tool.get("name"), str) and tool["name"]:
                yield tool["name"], tool.get("arguments", tool.get("input"))


def _valid_calls(call, parsed):
    raw = call.get("tool_calls")
    return raw is None or (isinstance(raw, list) and len(raw) == len(parsed))


def _arguments(tools):
    """Compare parsed arguments, ignoring generated IDs and JSON key order."""
    values = []
    for name, args in tools:
        if isinstance(args, str):
            try:
                args = json.loads(args, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                return None
        if not isinstance(args, dict):
            return None
        try:
            values.append((name, json.dumps(args, sort_keys=True, allow_nan=False)))
        except (ValueError, RecursionError):
            return None
    return values or None


def compare_responses(original, text, calls):
    """Multiset token overlap (Dice coefficient) and ordered tool agreement.

    Overlap estimates surface similarity only. It cannot decide whether
    either answer is true. Preserve the existing set-based tool verdict.
    """
    before, after = list(_tool_calls(original.get("tool_calls"))), list(_tool_calls(calls))
    a, b = _arguments(before), _arguments(after)
    source = original.get("content")
    similarity = None
    if isinstance(source, str) and isinstance(text, str) and source.strip() and text.strip():
        first = Counter(re.findall(r"\w+|[^\w\s]", source.casefold()))
        second = Counter(re.findall(r"\w+|[^\w\s]", text.casefold()))
        similarity = round(2 * (first & second).total() / (first.total() + second.total()), 6)
    names = [name for name, _ in before]
    replay_names = [name for name, _ in after]
    return {
        "orig_tools": sorted(set(names)), "replay_tools": sorted(set(replay_names)),
        "tool_sequence_match": names == replay_names,
        "tool_arguments_match": None if a is None or b is None else a == b,
        "text_similarity": similarity,
        "response_match": same_response(source or "", text or ""),
    }


def _subset(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and _subset(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(expected) == len(actual)
                and all(_subset(e, a) for e, a in zip(expected, actual, strict=True)))
    # JSON booleans must not match the numbers 1 and 0.
    return isinstance(expected, bool) == isinstance(actual, bool) and expected == actual


def _reject_constant(value):
    raise ValueError("Non-finite number")


def same_response(first, second):
    """Exact text or equal JSON values, independent of whitespace and object key order."""
    if first == second:
        return True
    if not first or not second:
        return False
    try:
        a, b = (json.loads(s, parse_constant=_reject_constant) for s in (first, second))
        return isinstance(a, (dict, list)) and _subset(a, b) and _subset(b, a)
    except (ValueError, RecursionError, TypeError):
        return False


def complete_response(call):
    # A partial response can contain the right word before failing.
    reason = str(call.get("stop_reason") or "").lower()
    return (call.get("status_code") in (None, 200)
            and not is_stream_error(call.get("error_detail"))
            and reason not in {"length", "max_tokens", "content_filter", "content_filtered",
                               "guardrail_intervened", "incomplete", "failed", "error",
                               "refusal", "blocked", "cancelled", "model_context_window_exceeded"})


def _grade(call, rule):
    text = call.get("content") or ""
    calls = list(_tool_calls(call.get("tool_calls")))
    tools = [name for name, _ in calls]
    results = {}
    if "exact" in rule:
        results["exact"] = same_response(rule["exact"], text)
    if "contains" in rule:
        results["contains"] = rule["contains"].casefold() in text.casefold()
    if "excludes" in rule:
        results["excludes"] = bool(text.strip()) and rule["excludes"].casefold() not in text.casefold()
    if "expected_arguments" in rule:
        expected = list(zip(rule["expected_tools"], rule["expected_arguments"], strict=True))
        results["arguments"] = _valid_calls(call, calls) and _arguments(calls) == _arguments(expected)
    if "expected_tools" in rule:
        results["tools"] = (_valid_calls(call, calls) and bool(text.strip() or tools)
                            and Counter(tools) == Counter(rule["expected_tools"]))
    if "expected_json" in rule:
        try:
            results["json"] = _subset(rule["expected_json"], json.loads(text, parse_constant=_reject_constant))
        except (ValueError, RecursionError):
            results["json"] = False
    if not complete_response(call):
        return dict.fromkeys(results, False)
    return results


def _reference_checks(original, candidate, *, check_text):
    """Explicit opt-in to using the entire original response as the expected result."""
    names = list(_tool_calls(original.get("tool_calls")))
    other = list(_tool_calls(candidate.get("tool_calls")))
    text = original.get("content") or ""
    results = {"tools": _valid_calls(original, names) and _valid_calls(candidate, other)
               and [t[0] for t in names] == [t[0] for t in other]}
    if check_text:
        results["response"] = same_response(text, candidate.get("content") or "")
    if names:
        args = _arguments(names)
        results["arguments"] = args is not None and args == _arguments(other)
    if not complete_response(candidate) or not (text.strip() or names):
        return dict.fromkeys(results, False)
    return results


def positive_expectation(rule):
    return any(rule.get(k) for k in ("reference", "exact", "contains", "expected_json", "expected_tools"))


def validate_rule(rule):
    if not isinstance(rule, dict) or not isinstance(rule.get("action_id"), str):
        raise ValueError("Each step needs its original action_id.")
    if set(rule) == {"action_id", "reference"} and rule["reference"] is True:
        return
    allowed = {"action_id", "contains", "excludes", "exact", "expected_tools",
               "expected_arguments", "expected_json"}
    if len(rule) == 1 or rule.keys() - allowed:
        raise ValueError("Supply text, expected tools or a JSON object for each step.")
    if "exact" in rule and not (isinstance(rule["exact"], str) and rule["exact"].strip()):
        raise ValueError("Expected answer cannot be blank.")
    if "contains" in rule and not (isinstance(rule["contains"], str) and rule["contains"].strip()):
        raise ValueError("Required text cannot be blank.")
    if "excludes" in rule and not (isinstance(rule["excludes"], str) and rule["excludes"].strip()):
        raise ValueError("A forbidden phrase cannot be blank.")
    if "expected_tools" in rule:
        names = rule["expected_tools"]
        if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
            raise ValueError("Expected tools must be an array of tool names.")
    if "expected_arguments" in rule:
        args = rule["expected_arguments"]
        if (not isinstance(args, list) or not args or len(args) != len(rule.get("expected_tools", []))
                or not all(isinstance(v, dict) for v in args)):
            raise ValueError("Supply one argument object for each expected tool, in order.")
        json.dumps(args, allow_nan=False)
    if "expected_json" in rule:
        obj = rule["expected_json"]
        if not isinstance(obj, dict) or not obj:
            raise ValueError("Required JSON fields must be a nonempty object.")
        json.dumps(obj, allow_nan=False)


def _cost(calls) -> Optional[float]:
    values = [call.get("cost_usd") for call in calls]
    if any(v is None or not math.isfinite(v) or v < 0 for v in values):
        return None
    return round(math.fsum(values), 8)


def evaluate_replay(pairs: dict, total: int, payload, *, known_size=True) -> dict:
    """Grade only authorized, successfully paired steps against explicit checks."""
    if (not isinstance(payload, dict) or payload.keys() - {"checks", "thresholds"}
            or not isinstance(payload.get("checks"), list) or not payload["checks"]):
        raise ValueError("Supply a nonempty checks array.")
    thresholds = payload.get("thresholds", {})
    validate_thresholds(thresholds)
    selected = {}
    steps = []
    for rule in payload["checks"]:
        validate_rule(rule)
        ref = rule["action_id"]
        if ref in selected or ref not in pairs:
            raise ValueError("Each action_id must identify a distinct completed step in this replay.")
        selected[ref] = pairs[ref]
        if rule.get("reference"):
            original, replay = selected[ref]
            check_text = bool(original.get("content") or replay.get("content"))
            before, after = (_reference_checks(original, call, check_text=check_text) for call in selected[ref])
        else:
            before, after = (_grade(call, rule) for call in selected[ref])
        steps.append({
            "action_id": ref,
            "original_passed": all(before.values()), "replay_passed": all(after.values()),
            "original_complete": complete_response(selected[ref][0]),
            "replay_complete": complete_response(selected[ref][1]),
            "checks": [{"kind": k, "original": result, "replay": after[k]}
                       for k, result in before.items()],
        })

    checks = [check for step in steps for check in step["checks"]]
    tools = [check for check in checks if check["kind"] == "tools"]
    result = {"steps": steps, "total": total, "evaluated": len(steps), "tools_evaluated": len(tools)}
    result["checks_evaluated"] = len(checks)
    result["regressions"] = sum(s["original_passed"] and not s["replay_passed"] for s in steps)
    result["improvements"] = sum(s["replay_passed"] and not s["original_passed"] for s in steps)
    for position, key in enumerate(("original", "replay")):
        result[key + "_passed"] = sum(step[key + "_passed"] for step in steps)
        result[key + "_checks_passed"] = sum(check[key] for check in checks)
        result[key + "_quality"] = result[key + "_checks_passed"] / len(checks)
        result[key + "_p95_latency_ms"] = p95_latency(pair[position] for pair in selected.values())
        result[key + "_tools_correct"] = sum(check[key] for check in tools)
        cost = _cost(pair[position] for pair in selected.values())
        passed = result[key + "_passed"]
        result[key + "_cost_usd"] = cost
        result[key + "_cost_per_pass_usd"] = cost / passed if cost is not None and passed else None
        result[key + "_success_rate"] = passed / len(steps)
        result[key + "_tool_accuracy"] = result[key + "_tools_correct"] / len(tools) if tools else None

    original_cost, replay_cost = result["original_cost_usd"], result["replay_cost_usd"]
    savings = (round(original_cost - replay_cost, 8)
               if original_cost is not None and replay_cost is not None else None)
    result["savings_usd"] = savings
    enough = known_size and len(selected) == total
    complete = all(s["original_complete"] and s["replay_complete"] for s in steps)
    positive = all(positive_expectation(rule) for rule in payload["checks"])
    valid_reference = all(not rule.get("reference") or step["original_passed"]
                          for rule, step in zip(payload["checks"], steps, strict=True))
    result["confidence"] = confidence(result) if enough and complete and positive and valid_reference else None
    result["thresholds"] = assess_thresholds(
        result, thresholds, complete=enough and complete and positive and valid_reference)
    recommendation = "insufficient"
    if not known_size:
        reason = "The initial size of this older batch is unknown. Full coverage cannot be verified."
    elif len(selected) != total:
        reason = "Every step needs a completed replay and explicit checks before comparing models."
    elif savings is None:
        reason = "At least one evaluated call has no recorded price."
    elif not complete:
        reason = "At least one response failed or was truncated. Review the incomplete steps."
    elif not valid_reference:
        reason = "The original has missing output or unreadable tool arguments. Choose explicit checks instead."
    elif any(not step["original_passed"] and not step["replay_passed"] for step in steps):
        recommendation = "review"
        reason = "Both models missed a requirement on the same step. Check the expected outcome and both answers."
    elif all(a.get("model_id") == b.get("model_id") and a.get("provider") == b.get("provider")
             for a, b in selected.values()):
        reason = "Both sides used the same model and provider."
    elif result["replay_passed"] != total:
        recommendation = "keep"
        reason = "The replay failed at least one required check. Review those steps before switching."
    elif savings <= 0:
        recommendation = "keep"
        reason = "The replay did not reduce recorded cost on these steps."
    elif not positive:
        reason = "Each step needs a positive expectation beyond excluding phrases or tools."
    elif result["thresholds"]["status"] == "insufficient":
        reason = "A required metric is unavailable. Review the missing measurements below."
    elif result["thresholds"]["status"] == "fail":
        recommendation = "keep"
        reason = "The replay missed an acceptance threshold. Review the measured values below."
    else:
        recommendation = "trial"
        reason = ("The replay passed every supplied check at lower recorded cost. "
                  "Validate on more tasks before switching. Tools were not executed.")
    return dict(result, recommendation=recommendation, reason=reason)
