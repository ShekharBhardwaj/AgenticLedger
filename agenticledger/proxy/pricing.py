"""
Per-token pricing for common models.
Cost is computed at capture time and stored with each call.

The prices themselves live in agenticledger/pricing_data/*.json — plain
data files, one per provider, that a contributor can update without
touching Python. See docs/pricing.md for how to add or correct a model.

User overrides (merged over the built-in table at startup):

  AGENTICLEDGER_PRICING       Inline JSON — useful for Docker env vars
                            e.g. '{"gpt-4o": [2.50, 10.00], "my-model": [1.00, 2.00]}'
                            A 4-element form also sets cache pricing:
                            '{"my-model": [in, out, cache_read, cache_write]}'

  AGENTICLEDGER_PRICING_FILE  Path to a JSON file with the same format
                            e.g. /etc/agenticledger/pricing.json

Prompt-cache pricing: when a model has no explicit cache entry, provider
conventions apply — Anthropic bills cache reads at 0.1x and cache writes at
1.25x the input rate (and reports them *outside* usage.input_tokens);
OpenAI bills cached prompt tokens at 0.5x the input rate (reported as a
*subset* of usage.prompt_tokens) and does not bill cache writes.
"""

import json
import logging
import os
import re
from typing import Optional

from ..pricing_update import valid_rate, validate_pack
from .normalize import CanonicalRequest, CanonicalResponse

logger = logging.getLogger(__name__)

# Prices per million tokens, loaded from agenticledger/pricing_data/*.json.
_PRICES: dict[str, tuple[float, float]] = {}
_SOURCES: dict[str, str] = {}

# (cache_read_per_million, cache_write_per_million) in USD — explicit entries
# only; models without one fall back to provider-convention multipliers in
# compute_cost(). Populated from packs and 4-element pricing overrides.
_CACHE_PRICES: dict[str, tuple[Optional[float], Optional[float]]] = {}


def _apply_pack(entry, source: str) -> None:
    pack = json.loads(entry.read_text())
    validate_pack(entry.name, pack)  # validate the whole pack before changing any rates
    for pattern, spec in pack["models"].items():
        _PRICES[pattern] = (float(spec["input"]), float(spec["output"]))
        _SOURCES[pattern] = source
        _CACHE_PRICES.pop(pattern, None)
        if "cache_read" in spec or "cache_write" in spec:
            _CACHE_PRICES[pattern] = (spec.get("cache_read"), spec.get("cache_write"))


def _load_packs() -> None:
    """Load every pricing pack. A malformed pack is skipped with a loud
    warning rather than taking the proxy down — but the test suite parses
    packs strictly, so a bad PR fails CI before it can ship."""
    from importlib import resources

    try:
        root = resources.files("agenticledger.pricing_data")
    except Exception as exc:  # packs missing from an unusual install
        logger.warning("pricing packs unavailable: %s", exc)
        return
    for entry in sorted(root.iterdir(), key=lambda e: e.name):
        if not entry.name.endswith(".json"):
            continue
        try:
            _apply_pack(entry, "builtin")
        except Exception as exc:
            logger.warning("pricing pack %s could not be loaded: %s", entry.name, exc)


_load_packs()


def _load_user_packs() -> None:
    """Packs installed by `agenticledger pricing update` override the
    built-ins pattern by pattern. Same forgiving posture as the built-in
    loader; the update command validated strictly before installing."""
    from pathlib import Path

    user_dir = Path.home() / ".agenticledger" / "pricing"
    if not user_dir.is_dir():
        return
    for entry in sorted(user_dir.glob("*.json")):
        try:
            _apply_pack(entry, "user_pack")
        except Exception as exc:
            logger.warning("user pricing pack %s could not be loaded: %s",
                           entry.name, exc)


_load_user_packs()

# Provider-convention cache multipliers applied to the input rate.
_CACHE_READ_MULT  = {"anthropic": 0.10, "openai": 0.50}
_CACHE_WRITE_MULT = {"anthropic": 1.25, "openai": 0.0}


def _apply_overrides(overrides: dict) -> None:
    if not isinstance(overrides, dict):
        raise ValueError("expected a model-to-rates object")
    for model, values in overrides.items():
        if not (model.strip() and isinstance(values, list) and len(values) in (2, 4)
                and all(valid_rate(v) for v in values)):
            logger.warning("Invalid pricing entry %r: expected two or four finite, "
                           "nonnegative rates", model)
            continue
        pattern = model.lower()
        _PRICES[pattern] = (float(values[0]), float(values[1]))
        _SOURCES[pattern] = "override"
        if len(values) == 4:
            _CACHE_PRICES[pattern] = (float(values[2]), float(values[3]))
        else:
            _CACHE_PRICES.pop(pattern, None)


def _load_overrides() -> None:
    """File entries take precedence over inline entries only if valid."""
    env_json = os.environ.get("AGENTICLEDGER_PRICING", "").strip()
    if env_json:
        try:
            _apply_overrides(json.loads(env_json))
        except Exception as exc:
            logger.warning("AGENTICLEDGER_PRICING is not valid JSON, ignoring: %s", exc)

    pricing_file = os.environ.get("AGENTICLEDGER_PRICING_FILE", "").strip()
    if pricing_file:
        try:
            with open(pricing_file) as f:
                _apply_overrides(json.load(f))
        except Exception as exc:
            logger.warning("AGENTICLEDGER_PRICING_FILE could not be loaded, ignoring: %s", exc)


_load_overrides()

# Models already warned about — one loud line per model, not per call.
_unpriced_warned: set[str] = set()


_SOURCE_PRIORITY = {"builtin": 0, "user_pack": 1, "override": 2}


# What may follow a known name without changing its price: dated
# snapshots and version stamps (-2025-10-06, -20250929, @20250929, -0613,
# -001, -v2, -v1:0) and -latest, @latest or :latest. Dots are already
# dashes when this runs.
_STAMPS = r"(?:-\d{4}-\d{2}-\d{2}|[-@]\d{8}|[-@]\d{3,4}|-v\d+(?::\d+)?|[-@:]latest)*"
_SAME_PRICE_TAIL = re.compile(_STAMPS)
# A name the user priced themselves also covers its tags, the way local
# runners write them (llama3.2:3b, qwen2.5-coder:7b-instruct): the user
# named the family on purpose. Packs do not get this: a gateway tag such
# as :free or :extended can be a different price.
_OVERRIDE_TAIL = re.compile(_STAMPS + r"(?::[a-z0-9][a-z0-9_-]*)?")


def _pattern(model_id: str) -> Optional[str]:
    """Match a known model name inside a gateway ID or dated snapshot.

    A letter or digit touching the front prevents a match, so foo3 is not
    billed as o3. After the name only a snapshot or version stamp may
    follow: any other ending is a different tier, modality or minor
    version (gpt-5-codex, gpt-5.5) and stays unpriced instead of
    inheriting the base price. A user override also covers a :tag.
    Equivalent dotted/dashed spellings prefer the higher-precedence source.
    """
    model = (model_id or "").lower().replace(".", "-")
    best = None
    rank = (0, -1)
    for pattern in _PRICES:
        if len(pattern) < rank[0] or not pattern:
            continue
        alias = pattern.replace(".", "-")
        start = model.find(alias)
        while start >= 0:
            tail = _OVERRIDE_TAIL if _SOURCES.get(pattern) == "override" else _SAME_PRICE_TAIL
            if ((start == 0 or not model[start - 1].isalnum())
                    and tail.fullmatch(model, start + len(alias))):
                priority = (len(pattern), _SOURCE_PRIORITY.get(_SOURCES.get(pattern), 2))
                if priority > rank:
                    best, rank = pattern, priority
                break
            start = model.find(alias, start + 1)
    return best


def _convention(provider: str) -> str:
    return "anthropic" if provider in ("anthropic", "bedrock") else "openai"


def _rates(pattern: str, provider: str) -> dict[str, float]:
    input_rate, output_rate = _PRICES[pattern]
    # A Claude model may arrive in an OpenAI envelope. The model sets
    # prices, while _at_rates uses the wire to interpret token totals.
    convention = "anthropic" if "claude-" in pattern else _convention(provider)
    read, write = _CACHE_PRICES.get(pattern, (None, None))
    if read is None:
        read = input_rate * _CACHE_READ_MULT[convention]
    # A custom write price applies to all writes. A read-only override
    # preserves the provider's separate default rates for both lifetimes.
    if write is None:
        write = input_rate * _CACHE_WRITE_MULT[convention]
        long_write = input_rate * 2 if convention == "anthropic" else write
    else:
        long_write = write
    return {"input": input_rate, "output": output_rate, "cache_read": read,
            "cache_write": write, "cache_write_1h": long_write}


def lookup_rates(model_id: str, provider: str = "") -> Optional[dict]:
    """USD per million tokens for estimates and the cache audit."""
    pattern = _pattern(model_id)
    return _rates(pattern, provider) if pattern is not None else None


def compute_cost(
    model_id: str,
    tokens_in: Optional[int],
    tokens_out: Optional[int],
    cache_read_tokens: Optional[int] = None,
    cache_write_tokens: Optional[int] = None,
    provider: str = "",
    *,
    cache_write_1h_tokens: Optional[int] = None,
) -> Optional[float]:
    """Return the estimated USD cost, preserving unknown versus actual zero.

    Anthropic and Bedrock report reads and writes outside input. OpenAI
    reports reads (and any separately priced writes) as subsets of input.
    Reasoning is included in output on both OpenAI wires.
    """
    if tokens_in is None and tokens_out is None and not (cache_read_tokens or cache_write_tokens):
        return None
    rates = lookup_rates(model_id, provider)
    if rates is None:
        if model_id not in _unpriced_warned:
            _unpriced_warned.add(model_id)
            safe_id = (model_id or "").replace("\r", " ").replace("\n", " ")
            logger.warning(
                "No pricing for model %r — cost recorded as unknown (not $0). "
                "Budgets and alerts will not see this spend. Add a rate via "
                "AGENTICLEDGER_PRICING='{\"%s\": [in_per_M, out_per_M]}'.",
                safe_id, safe_id,
            )
        return None
    return _at_rates(rates, tokens_in, tokens_out, cache_read_tokens, cache_write_tokens,
                     cache_write_1h_tokens, provider)


def _at_rates(rates, tokens_in, tokens_out, cache_read_tokens, cache_write_tokens,
              cache_write_1h_tokens, provider):
    reads = cache_read_tokens or 0
    writes = cache_write_tokens or 0
    long_writes = min(writes, cache_write_1h_tokens or 0)
    fresh = tokens_in or 0
    if _convention(provider) == "openai":
        fresh = max(fresh - reads - (writes if rates["cache_write"] else 0), 0)
    cost = (
        fresh * rates["input"] + reads * rates["cache_read"]
        + (writes - long_writes) * rates["cache_write"]
        + long_writes * rates["cache_write_1h"]
        + (tokens_out or 0) * rates["output"]
    ) / 1_000_000
    return round(cost, 8)


def price_evidence(req: CanonicalRequest, resp: CanonicalResponse) -> dict:
    """Snapshot the effective model, USD/MTok rates and inputs used at capture."""
    model_id = resp.pricing_model_id or req.model_id
    pattern = rates = None
    if resp.provider_cost_usd is not None:
        source = "provider_reported"
    elif resp.stop_reason in ("count_tokens", "blocked"):
        source = "free"
    elif (resp.tokens_in is None and resp.tokens_out is None
          and not (resp.cache_read_tokens or resp.cache_write_tokens)):
        source = "missing_usage"
    elif resp.cost_usd is None:
        source = "unpriced"
    else:
        pattern = _pattern(model_id)
        if pattern is not None:
            rates = _rates(pattern, req.provider)
        # Imported calls can carry an amount from another pricing system.
        # Never present a current table match as proof of that amount.
        if rates and resp.cost_usd == _at_rates(
                rates, resp.tokens_in, resp.tokens_out, resp.cache_read_tokens,
                resp.cache_write_tokens, resp.cache_write_1h_tokens, req.provider):
            source = _SOURCES.get(pattern, "override")
        else:
            source = "recorded"
            pattern = rates = None
    return {
        "source": source, "model_id": model_id, "pattern": pattern, "rates": rates,
        "convention": _convention(req.provider), "cost_usd": resp.cost_usd,
        "usage": {"input": resp.tokens_in, "output": resp.tokens_out,
                  "cache_read": resp.cache_read_tokens, "cache_write": resp.cache_write_tokens,
                  "cache_write_1h": resp.cache_write_1h_tokens, "reasoning": resp.reasoning_tokens},
    }


def has_price(model_id: str) -> bool:
    return _pattern(model_id) is not None


def infer_provider(model_id: str) -> str:
    """Best-effort provider guess from a model name — used by cost what-if
    and cross-provider replay to pick the right cache convention and wire
    format. Unknown families return "" (plain input/output pricing)."""
    m = (model_id or "").lower()
    if m.startswith("claude") or "anthropic" in m:
        return "anthropic"
    if m.startswith(("gpt", "o1", "o3", "o4", "chatgpt", "text-embedding", "davinci")):
        return "openai"
    return ""
