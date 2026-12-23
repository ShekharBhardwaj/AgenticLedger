"""
Aggregated spend reports — the data behind the web app's Reports view and
the daily digest webhook.

The store supplies raw per-day / per-model / per-agent aggregates; this
module derives the numbers that need pricing knowledge, chiefly cache
savings: what the cached prompt traffic would have cost at full input
rates minus what it actually cost under each provider's convention
(Anthropic: reads 0.1x and writes 1.25x alongside input_tokens; OpenAI:
the cached subset of prompt_tokens at 0.5x). Savings are signed — heavy
cache writes that are never read back can make caching a net cost, and
the report says so rather than clamping to zero.
"""

from typing import Any, Optional

from .pricing import compute_cost


def _cache_savings(
    model_id: str,
    provider: Optional[str],
    tokens_in: int,
    cache_read: int,
    cache_write: int,
    cache_write_1h: int = 0,
) -> Optional[float]:
    """Signed savings for one model's aggregate cache traffic. Linear in
    token counts, so computing on sums equals summing per call."""
    if not cache_read and not cache_write:
        return 0.0
    if provider in ("anthropic", "bedrock"):
        # Without caching, reads and writes would all be plain input tokens.
        without = compute_cost(model_id, tokens_in + cache_read + cache_write, 0)
        actual = compute_cost(
            model_id, tokens_in, 0,
            cache_read_tokens=cache_read, cache_write_tokens=cache_write,
            provider="anthropic", cache_write_1h_tokens=cache_write_1h,
        )
    elif provider in ("openai", "azure-openai"):
        # Cached tokens are a subset of prompt tokens — the no-cache prompt
        # is the same size, just billed at the full rate.
        without = compute_cost(model_id, tokens_in, 0)
        actual = compute_cost(
            model_id, tokens_in, 0,
            cache_read_tokens=cache_read, cache_write_tokens=cache_write,
            provider="openai",
        )
    else:
        return None
    if without is None or actual is None:  # unpriced model
        return None
    return without - actual


def add_cache_savings(models: list[dict[str, Any]]) -> None:
    """Add signed savings to the model rows shared by JSON and CSV."""
    for row in models:
        row["cache_savings_usd"] = _cache_savings(
            row.get("model_id") or "",
            row.get("provider"),
            int(row.get("tokens_in") or 0),
            int(row.get("cache_read_tokens") or 0),
            int(row.get("cache_write_tokens") or 0),
            int(row.get("cache_write_1h_tokens") or 0),
        )


def build_report(
    daily: list[dict[str, Any]],
    models: list[dict[str, Any]],
    agents: list[dict[str, Any]],
    days: int,
    teams: Optional[list[dict[str, Any]]] = None,
    projects: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Assemble the /api/reports payload from the store's raw aggregates."""
    add_cache_savings(models)
    totals = {
        "unpriced_calls": sum(int(r.get("unpriced_calls") or 0) for r in daily),
        "total_cost_usd": sum(float(r.get("cost_usd") or 0) for r in daily),
        # The part of the total that is estimated (calls with no reported usage).
        "estimated_cost_usd": sum(float(r.get("estimated_cost_usd") or 0) for r in daily),
        "call_count": sum(int(r.get("call_count") or 0) for r in daily),
        "error_calls": sum(int(r.get("error_calls") or 0) for r in daily),
        "blocked_calls": sum(int(r.get("blocked_calls") or 0) for r in daily),
        "tokens_in": sum(int(r.get("tokens_in") or 0) for r in daily),
        "tokens_out": sum(int(r.get("tokens_out") or 0) for r in daily),
        "cache_read_tokens": sum(int(r.get("cache_read_tokens") or 0) for r in daily),
        "cache_write_tokens": sum(int(r.get("cache_write_tokens") or 0) for r in daily),
        "cache_write_1h_tokens": sum(int(r.get("cache_write_1h_tokens") or 0) for r in daily),
        "reasoning_tokens": sum(int(r.get("reasoning_tokens") or 0) for r in daily),
        "cache_savings_usd": (None if any(r["cache_savings_usd"] is None for r in models)
                              else sum(r["cache_savings_usd"] for r in models)),
    }
    return {"days": days, "totals": totals, "daily": daily, "models": models,
            "agents": agents, "teams": teams or [], "projects": projects or []}


def digest_text(report: dict[str, Any], hours: int = 24) -> str:
    """One-message summary of the report window — Slack-incoming-webhook
    friendly (plain `text` with mrkdwn), readable in any generic receiver."""
    def subtotal(row):
        missing = row.get("unpriced_calls") or 0
        if missing and missing == row["call_count"]:
            return f"unpriced ({missing} calls)"
        cost = row.get("total_cost_usd", row.get("cost_usd")) or 0
        return (f"${cost:.2f}" + (" (includes estimate)" if row.get("estimated_cost_usd") else "")
                + (f" + {missing} unpriced" if missing else ""))

    t = report["totals"]
    lines = [
        f"*Agentic Ledger — last {hours}h*",
        f"Spend: {subtotal(t)} across {t['call_count']} calls"
        + (f" ({t['error_calls']} errored)" if t["error_calls"] else "")
        + (f" ({t['blocked_calls']} blocked by budget)" if t.get("blocked_calls") else ""),
        f"Tokens: {t['tokens_in']:,} in / {t['tokens_out']:,} out",
    ]
    if t["cache_savings_usd"] is None:
        lines.append("Prompt cache savings unknown because some rates are missing.")
    elif t["cache_read_tokens"] or t["cache_write_tokens"]:
        verb = "saved" if t["cache_savings_usd"] >= 0 else "cost an extra"
        lines.append(
            f"Prompt cache {verb} ${abs(t['cache_savings_usd']):.2f} "
            f"({t['cache_read_tokens']:,} reads / {t['cache_write_tokens']:,} writes)"
        )
    top_models = sorted(
        report["models"], key=lambda r: float(r.get("cost_usd") or 0), reverse=True
    )[:3]
    if top_models:
        lines.append("Top models: " + ", ".join(
            f"{m['model_id']} {subtotal(m)}" for m in top_models
        ))
    top_agents = sorted(
        report["agents"], key=lambda r: float(r.get("cost_usd") or 0), reverse=True
    )[:3]
    if top_agents:
        lines.append("Top agents: " + ", ".join(
            f"{a['agent_name']} {subtotal(a)}" for a in top_agents
        ))
    return "\n".join(lines)


def estimate_whatif(rows: list[dict[str, Any]], target_model: str,
                    target_provider: str) -> Optional[dict[str, Any]]:
    """Reprice captured token counts against another model — no API calls.
    Returns None when the target model has no pricing. Cache tokens are
    repriced under the target provider's convention; the result is an
    estimate (tokenizers differ between model families) and says so."""
    actual = 0.0
    estimated = 0.0
    counted = unpriced = missing_usage = 0
    for row in rows:
        tokens_in = int(row.get("tokens_in") or 0)
        tokens_out = int(row.get("tokens_out") or 0)
        reads = int(row.get("cache_read_tokens") or 0)
        writes = int(row.get("cache_write_tokens") or 0)
        if not (tokens_in or tokens_out or reads or writes):
            if row.get("cost_usd") != 0 and not (row.get("error_detail") or "").startswith("blocked:"):
                missing_usage += 1
            continue  # no usage to reprice
        # Anthropic reports both cache buckets outside input_tokens.
        # OpenAI includes reads in prompt_tokens and treats freshly
        # written tokens as ordinary input. Count each token once.
        source = row.get("provider") or target_provider
        uncached = (tokens_in if source in ("anthropic", "bedrock")
                    else max(tokens_in - reads - writes, 0))
        if target_provider not in ("anthropic", "bedrock"):
            tokens_in = uncached + reads + writes
        else:
            tokens_in = uncached
        cost = compute_cost(
            target_model, tokens_in, tokens_out,
            cache_read_tokens=reads, cache_write_tokens=writes,
            provider=target_provider, cache_write_1h_tokens=row.get("cache_write_1h_tokens"),
        )
        if cost is None:
            return None
        estimated += cost
        if row.get("cost_usd") is None:
            unpriced += 1
        else:
            actual += float(row["cost_usd"])
        counted += 1
    return {
        "target_model": target_model,
        "target_provider": target_provider or None,
        "calls": counted,
        "unpriced_calls": unpriced + missing_usage,
        "missing_usage_calls": missing_usage,
        "actual_cost_usd": None if unpriced or missing_usage or not counted else round(actual, 8),
        "estimated_cost_usd": round(estimated, 8) if counted and not missing_usage else None,
        "delta_usd": (None if unpriced or missing_usage or not counted
                      else round(estimated - actual, 8)),
        "note": "estimate: token counts from the original captures; "
                "tokenizers and cache behavior differ between model families",
    }
