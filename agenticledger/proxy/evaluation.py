"""Offline replay comparisons. User criteria are request-local and never executed."""

import json
import math
import re
from collections import Counter
from typing import Optional

from .stream import is_stream_error


def _tool_calls(calls):
    for item in calls or ():
        if isinstance(item, dict):
            tool = item.get("function") or item
            if isinstance(tool, dict) and isinstance(tool.get("name"), str) and tool["name"]:
                yield tool["name"], tool.get("arguments", tool.get("input"))


def _arguments(tools):
    """Compare parsed arguments, ignoring generated IDs and JSON key order."""
    values = []
    for name, args in tools:
        if isinstance(args, str):
            try:
                args = json.loads(args)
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
    tools = [name for name, _ in _tool_calls(call.get("tool_calls"))]
    results = {}
    if "exact" in rule:
        results["exact"] = same_response(rule["exact"], text)
    if "contains" in rule:
        results["contains"] = rule["contains"].casefold() in text.casefold()
    if "expected_tools" in rule:
        results["tools"] = (bool(text.strip() or tools)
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
    results = {"tools": [t[0] for t in names] == [t[0] for t in other]}
    if check_text:
        results["response"] = same_response(text, candidate.get("content") or "")
    if names:
        args = _arguments(names)
        results["arguments"] = args is not None and args == _arguments(other)
    if not complete_response(candidate) or not (text.strip() or names):
        return dict.fromkeys(results, False)
    return results


def validate_rule(rule):
    if not isinstance(rule, dict) or not isinstance(rule.get("action_id"), str):
        raise ValueError("Each step needs its original action_id.")
    if set(rule) == {"action_id", "reference"} and rule["reference"] is True:
        return
    if len(rule) == 1 or rule.keys() - {"action_id", "contains", "exact", "expected_tools", "expected_json"}:
        raise ValueError("Supply text, expected tools or a JSON object for each step.")
    if "exact" in rule and not (isinstance(rule["exact"], str) and rule["exact"].strip()):
        raise ValueError("Expected answer cannot be blank.")
    if "contains" in rule and not (isinstance(rule["contains"], str) and rule["contains"].strip()):
        raise ValueError("Required text cannot be blank.")
    if "expected_tools" in rule:
        names = rule["expected_tools"]
        if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
            raise ValueError("Expected tools must be an array of tool names.")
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
    if (not isinstance(payload, dict) or set(payload) != {"checks"}
            or not isinstance(payload["checks"], list) or not payload["checks"]):
        raise ValueError("Supply a nonempty checks array.")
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
            "checks": [{"kind": k, "original": result, "replay": after[k]}
                       for k, result in before.items()],
        })

    checks = [check for step in steps for check in step["checks"]]
    tools = [check for check in checks if check["kind"] == "tools"]
    result = {"steps": steps, "total": total, "evaluated": len(steps), "tools_evaluated": len(tools)}
    for position, key in enumerate(("original", "replay")):
        result[key + "_passed"] = sum(step[key + "_passed"] for step in steps)
        result[key + "_quality"] = sum(check[key] for check in checks) / len(checks)
        result[key + "_tools_correct"] = sum(check[key] for check in tools)
        result[key + "_cost_usd"] = _cost(pair[position] for pair in selected.values())

    original_cost, replay_cost = result["original_cost_usd"], result["replay_cost_usd"]
    savings = (round(original_cost - replay_cost, 8)
               if original_cost is not None and replay_cost is not None else None)
    recommendation = "insufficient"
    if not known_size:
        reason = "The initial size of this older batch is unknown. Full coverage cannot be verified."
    elif len(selected) != total:
        reason = "Every step needs a completed replay and explicit checks before comparing models."
    elif savings is None:
        reason = "At least one evaluated call has no recorded price."
    elif any(not complete_response(call) for pair in selected.values() for call in pair):
        reason = "At least one response failed or was truncated. Review the incomplete steps."
    elif any(rule.get("reference") and not step["original_passed"]
             for rule, step in zip(payload["checks"], steps, strict=True)):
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
    elif any(set(rule) == {"action_id", "expected_tools"} and not rule["expected_tools"]
             for rule in payload["checks"]):
        reason = "Each step needs a positive expectation beyond the absence of tools."
    else:
        recommendation = "trial"
        reason = ("The replay passed every supplied check at lower recorded cost. "
                  "Validate on more tasks before switching. Tools were not executed.")
    return dict(result, savings_usd=savings, recommendation=recommendation, reason=reason)
