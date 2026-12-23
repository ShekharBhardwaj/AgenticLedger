"""Pricing packs: the data files a contributor edits, held to a strict
schema, plus golden cost assertions pinning the math to known rates.

The runtime loader is forgiving (a bad pack logs and is skipped so the
proxy never dies over a typo); THIS file is the strict gate. A pricing PR
that misspells a key or drops a model fails here, in CI, with a message
naming the file.
"""

import json
from importlib import resources

import pytest

from agenticledger.proxy.pricing import _PRICES, _pattern, compute_cost, lookup_rates

ALLOWED_KEYS = {"input", "output", "cache_read", "cache_write", "note"}


def _packs():
    root = resources.files("agenticledger.pricing_data")
    return [e for e in sorted(root.iterdir(), key=lambda e: e.name)
            if e.name.endswith(".json")]


def test_every_pack_parses_and_follows_the_schema():
    assert _packs(), "no pricing packs found"
    for entry in _packs():
        pack = json.loads(entry.read_text())  # strict: a bad pack raises here
        assert pack.get("provider"), f"{entry.name}: missing provider"
        assert pack.get("models"), f"{entry.name}: no models"
        for pattern, spec in pack["models"].items():
            where = f"{entry.name}: {pattern!r}"
            assert pattern == pattern.lower(), f"{where}: patterns are lowercase"
            unknown = set(spec) - ALLOWED_KEYS
            assert not unknown, f"{where}: unknown keys {unknown} (typo?)"
            for key in ("input", "output"):
                assert key in spec, f"{where}: missing {key}"
                assert isinstance(spec[key], (int, float)), f"{where}: {key} not a number"
                assert spec[key] >= 0, f"{where}: negative {key}"


def test_all_packs_loaded_into_the_table():
    total = sum(len(json.loads(e.read_text())["models"]) for e in _packs())
    assert len(_PRICES) >= total


# ── Golden costs: the accuracy harness's foundation ──────────────────────────
# Exact expected dollars for representative calls. If a provider changes a
# price, the pack changes AND the golden here changes in the same PR — the
# pair is the review surface.

GOLDENS = [
    # (model, tokens_in, tokens_out, cache_read, cache_write, provider, expected_usd)
    ("gpt-4o", 1_000_000, 1_000_000, None, None, "openai", 12.50),
    ("gpt-4o-mini", 1_000_000, 0, None, None, "openai", 0.15),
    ("claude-opus-5", 1_000_000, 1_000_000, None, None, "anthropic", 30.00),
    ("claude-sonnet-5", 1_000_000, 0, None, None, "anthropic", 2.00),
    ("claude-sonnet-5-5", 0, 0, 1_000_000, 0, "anthropic", 0.10),
    ("claude-opus-5.5", 0, 0, 1_000_000, 0, "anthropic", 0.20),
    ("claude-fable-5-2", 1_000_000, 0, 0, 0, "anthropic", 8.00),
    ("gemini-2.5-pro", 100_000, 0, 100_000, 0, "openai", 0.0125),
    ("gemini-2.5-flash", 1_000_000, 0, 1_000_000, 0, "openai", 0.03),
    ("gemini-2.5-flash-lite", 1_000_000, 0, 1_000_000, 0, "openai", 0.01),
    # Anthropic cache: reads 0.1x input, writes 1.25x input, billed on top.
    ("claude-opus-5", 100, 0, 1_000_000, 0, "anthropic", 0.5005),
    ("claude-opus-5", 0, 0, 0, 1_000_000, "anthropic", 6.25),
    # OpenAI cache: cached tokens are a SUBSET of tokens_in at 0.5x.
    ("gpt-4o", 1_000_000, 0, 500_000, 0, "openai", 1.875),
    ("gemini-2.5-flash", 1_000_000, 1_000_000, None, None, "", 2.80),
]


@pytest.mark.parametrize("model,tin,tout,cr,cw,provider,expected", GOLDENS)
def test_golden_costs(model, tin, tout, cr, cw, provider, expected):
    got = compute_cost(model, tin, tout, cache_read_tokens=cr,
                       cache_write_tokens=cw, provider=provider)
    assert got == pytest.approx(expected, abs=1e-9), (
        f"{model}: expected ${expected}, ledger computed ${got}")


def test_gateway_ids_resolve_to_the_same_rate():
    plain = compute_cost("claude-3-5-sonnet", 1000, 1000, provider="anthropic")
    for gateway_id in (
        "anthropic/claude-3.5-sonnet",                       # OpenRouter
        "us.anthropic.claude-3-5-sonnet-20241022-v2:0",      # Bedrock
    ):
        assert compute_cost(gateway_id, 1000, 1000, provider="anthropic") == plain


def test_longest_pattern_wins():
    mini = compute_cost("gpt-4o-mini", 1_000_000, 0, provider="openai")
    assert mini == 0.15  # not the 2.50 of the shorter "gpt-4o" pattern


@pytest.mark.parametrize("model,total", [
    ("gpt-5-pro", 135), ("gpt-5.2-pro", 189), ("gpt-5.4-pro", 210),
    ("gpt-5.5-pro", 210), ("o1-pro", 750), ("o3-pro", 100),
])
def test_pro_rates_win_over_base_in_gateway_snapshots(model, total):
    assert compute_cost(f"openai/{model}-2026-01-01", 1_000_000, 1_000_000,
                        provider="openai") == total


def test_unknown_pro_does_not_fall_back_to_base():
    assert compute_cost("openai/gpt-5.99-pro", 100, 10) is None


# ── The matching rule ────────────────────────────────────────────────────────
# After a known name only a snapshot or version stamp may follow. Any other
# ending is a different tier, modality or minor version: it needs its own
# entry, and until it has one the cost is unknown, never the base price.

SAME_PRICE = [
    # (model id as it arrives, the entry it must match)
    ("gpt-5-2025-08-07", "gpt-5"),
    ("gpt-5-pro-2025-10-06", "gpt-5-pro"),
    ("gpt-4-0613", "gpt-4"),
    ("gpt-3.5-turbo-0125", "gpt-3.5-turbo"),
    ("gpt-4o-latest", "gpt-4o"),
    ("openai/gpt-4o-mini-2024-07-18", "gpt-4o-mini"),
    ("azure/gpt-4.1", "gpt-4.1"),
    ("claude-sonnet-4-5-20250929", "claude-sonnet-4-5"),
    ("claude-sonnet-4-5@20250929", "claude-sonnet-4-5"),
    ("vertex_ai/claude-sonnet-4-5@20250929", "claude-sonnet-4-5"),
    ("claude-3-5-sonnet-v2@20241022", "claude-3-5-sonnet"),
    ("claude-3-5-sonnet-latest", "claude-3-5-sonnet"),
    ("anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5"),
    ("us.anthropic.claude-3-5-sonnet-20241022-v2:0", "claude-3-5-sonnet"),
    ("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0", "claude-3-5-sonnet"),
    ("anthropic/claude-3.7-sonnet", "claude-3-7-sonnet"),
    ("claude-opus-4-20250514", "claude-opus-4"),
    ("claude-opus-4-1-20250805", "claude-opus-4-1"),
    ("gemini-1.5-pro-001", "gemini-1.5-pro"),
    ("models/gemini-2.5-flash", "gemini-2.5-flash"),
    ("typesafe/jev-latest", "jev"),
    ("typesafe/jev-1.13", "jev-1.13"),
    ("typesafe/jev-1.14", "jev-1.14"),
    ("gemini-1.5-pro@001", "gemini-1.5-pro"),
    ("gpt-4@0613", "gpt-4"),
    ("claude-3-5-sonnet@latest", "claude-3-5-sonnet"),
    ("gpt-4o:latest", "gpt-4o"),
]


@pytest.mark.parametrize("model,entry", SAME_PRICE)
def test_snapshots_and_gateway_ids_keep_the_listed_price(model, entry):
    assert _pattern(model) == entry


UNPRICED = [
    # a different tier or modality after a known name
    "o3-ultra", "o4-mini-pro", "gpt-5-ultra", "gpt-5-max", "gpt-5_pro",
    "gpt-5-mini-pro", "gpt-5.4-mini-pro", "gpt-4o-pro", "gpt-6-sol-pro",
    "gpt-6-luna-pro", "gpt-5-codex-mini", "gpt-5.4-codex", "gpt-5-search-api",
    "gpt-4o:free", "anthropic/claude-3.5-sonnet:beta", "gpt-5.5-chat-latest",
    "gpt-5-image", "gpt-4o-realtime-preview", "gpt-4o-audio-preview",
    "gpt-4o-transcribe", "gpt-4o-mini-tts", "gpt-4-32k", "gpt-4-1106-preview",
    "gpt-3.5-turbo-instruct", "o1-preview", "gemini-2.0-flash-lite",
    "gemini-1.5-flash-8b", "claude-opus-5-fast", "claude-3-opus-extended",
    "ft:gpt-4o-mini-2024-07-18:acme::abc123", "typesafe/jev-turbo",
    # a minor version must not fall back to its major
    "gpt-5.3", "gpt-5.5-ultra", "gpt-6.4-sol", "gpt-6.1-astra", "o3.5", "claude-opus-5-7",
    "claude-sonnet-4.9", "gemini-2.5.1-pro", "typesafe/jev-1.15",
    # a stamp does not rescue an unknown ending
    "gpt-5-ultra-2026-01-01", "openai/gpt-5.3-2026-01-01",
]


@pytest.mark.parametrize("model", UNPRICED)
def test_unknown_ending_is_unpriced_not_the_base_price(model):
    assert _pattern(model) is None
    assert lookup_rates(model, "openai") is None
    assert compute_cost(model, 1_000_000, 1_000_000, provider="openai") is None


# Variants that used to be billed at the base rate and now have their own
# entry, checked against the provider's page: (model, in + out for 1M each).
OWN_ENTRY = [
    ("gpt-5.5", 35.00), ("gpt-5.1", 11.25), ("gpt-5-codex", 11.25),
    ("gpt-5.1-codex-max", 11.25), ("gpt-5.3-codex", 15.75),
    ("gpt-5-chat-latest", 11.25), ("o3-deep-research", 50.00),
    ("o4-mini-deep-research", 10.00), ("o4-mini-deep-research-2025-06-26", 10.00),
    ("claude-opus-5-6", 24.00), ("claude-sonnet-5-6", 12.00),
    ("claude-opus-4-1", 90.00), ("claude-sonnet-4-6", 18.00),
    # Real ids that took the right price from a shorter name before the rule.
    ("gpt-5.1-codex", 11.25), ("gpt-5.1-codex-mini", 2.25), ("gpt-5.2-codex", 15.75),
    ("gpt-5.1-chat-latest", 11.25), ("gpt-5.2-chat-latest", 15.75),
    ("claude-opus-4-0", 90.00), ("claude-sonnet-4-0", 18.00),
    # The ids current agent CLIs send, read from the provider pages.
    ("claude-haiku-5-5", 0.60), ("anthropic.claude-haiku-5-5", 0.60),
    ("global.anthropic.claude-haiku-5-5-v1:0", 0.60),
    ("anthropic/claude-haiku-5.5", 0.60),
    ("gpt-6.3-astra", 48.00), ("gpt-6.2-astra", 48.00), ("gpt-6.2-sol", 12.00),
    ("gpt-6.1-sol", 12.00), ("gpt-6.1-terra", 6.00), ("opencode/gpt-6.1-sol", 12.00),
    ("gpt-6-sol", 12.00), ("gpt-6-luna", 0.60),
    ("gpt-5.6-sol", 35.00), ("gpt-5.6-terra", 14.00), ("gpt-5.6-luna", 1.40),
    ("gpt-5.3-chat-latest", 15.75),
    ("gemini-3.8-flash", 9.00), ("gemini-3.6-flash", 9.00),
    ("gemini-3.5-flash-lite", 2.80), ("gemini-3.1-flash-lite", 1.75),
    ("gemini-3.1-pro-preview", 14.00), ("gemini-3.1-pro-preview-customtools", 14.00),
    ("gemini-3-flash-preview", 3.50),
]

# Cache writes on the OpenAI rows that list one (30-minute write, per 1M).
OWN_CACHE_WRITE = [
    ("gpt-6-sol", 2.50), ("gpt-6-luna", 0.125), ("gpt-6.1-sol", 2.50),
    ("gpt-6.1-terra", 1.25), ("gpt-6.2-sol", 2.50), ("gpt-6.2-astra", 10.00),
    ("gpt-6.3-astra", 10.00), ("gpt-5.6-sol", 6.25), ("gpt-5.6-terra", 2.50),
    ("gpt-5.6-luna", 0.25),
]

# The cached-input rate of each entry added with the rule, per 1M tokens.
OWN_CACHE_READ = [
    ("gpt-5.5", 0.50), ("gpt-5.1", 0.125), ("gpt-5-codex", 0.125),
    ("gpt-5.1-codex-max", 0.125), ("gpt-5.3-codex", 0.175), ("gpt-5-chat-latest", 0.125),
    ("o3-deep-research", 2.50), ("o4-mini-deep-research", 0.50),
    ("gpt-5.1-codex", 0.125), ("gpt-5.1-codex-mini", 0.025), ("gpt-5.2-codex", 0.175),
    ("gpt-5.1-chat-latest", 0.125), ("gpt-5.2-chat-latest", 0.175),
    ("claude-opus-5-6", 0.20), ("claude-sonnet-5-6", 0.10),
    ("claude-opus-4-0", 1.50), ("claude-sonnet-4-0", 0.30),
    ("claude-haiku-5-5", 0.01), ("gpt-6-sol", 0.20), ("gpt-6-luna", 0.01),
    ("gpt-6.1-sol", 0.10), ("gpt-6.1-terra", 0.05), ("gpt-6.2-sol", 0.10),
    ("gpt-6.2-astra", 0.40), ("gpt-6.3-astra", 0.40), ("gpt-5.6-sol", 0.50),
    ("gpt-5.6-terra", 0.20), ("gpt-5.6-luna", 0.02), ("gpt-5.3-chat-latest", 0.175),
    ("gemini-3.8-flash", 0.15), ("gemini-3.5-flash-lite", 0.03),
    ("gemini-3.1-flash-lite", 0.025), ("gemini-3.1-pro-preview", 0.20),
    ("gemini-3-flash-preview", 0.05),
]


@pytest.mark.parametrize("model,rate", OWN_CACHE_WRITE)
def test_cache_write_rate_of_each_added_entry(model, rate):
    assert lookup_rates(model, "openai")["cache_write"] == pytest.approx(rate)


def test_haiku_5_5_uses_claude_cache_write_defaults():
    rates = lookup_rates("claude-haiku-5-5", "anthropic")
    assert rates["cache_write"] == pytest.approx(0.125)
    assert rates["cache_write_1h"] == pytest.approx(0.20)


@pytest.mark.parametrize("model,rate", OWN_CACHE_READ)
def test_cached_input_rate_of_each_added_entry(model, rate):
    assert lookup_rates(model)["cache_read"] == pytest.approx(rate)


@pytest.mark.parametrize("model,total", OWN_ENTRY)
def test_variants_with_their_own_entry(model, total):
    assert compute_cost(model, 1_000_000, 1_000_000) == total


def test_minor_version_does_not_take_the_major_price():
    assert _pattern("gpt-5.5") == "gpt-5.5"
    assert lookup_rates("gpt-5.5", "openai")["cache_read"] == 0.50
    assert _pattern("claude-opus-5-6-20261101") == "claude-opus-5-6"
    assert lookup_rates("claude-opus-5-6", "anthropic")["cache_read"] == 0.20


def test_the_rule_applies_to_user_overrides_too(monkeypatch):
    from agenticledger.proxy import pricing
    monkeypatch.setitem(pricing._PRICES, "house-model", (1.0, 2.0))
    monkeypatch.setitem(pricing._SOURCES, "house-model", "override")
    assert _pattern("gateway/house-model-2026-01-01") == "house-model"
    assert _pattern("house-model-large") is None
    assert _pattern("house-model.5") is None


def test_a_user_override_covers_the_tags_of_its_model(monkeypatch):
    """Local runners tag their models (llama3.2:3b). An override written by
    family name priced those before the rule and still does. A pack entry
    does not: a gateway tag can be a different price."""
    from agenticledger.proxy import pricing
    monkeypatch.setenv("AGENTICLEDGER_PRICING",
                       '{"llama3.2": [0.1, 0.2], "qwen2.5-coder": [1, 2], "my-model": [1, 2]}')
    pricing._load_overrides()
    for model in ("llama3.2", "llama3.2:latest", "llama3.2:3b", "ollama/llama3.2:3b",
                  "llama3.2:3b-instruct-q4_K_M"):
        assert compute_cost(model, 1_000_000, 1_000_000) == pytest.approx(0.3), model
    assert compute_cost("qwen2.5-coder:7b", 1_000_000, 1_000_000) == 3.0
    assert compute_cost("my-model:free", 1_000_000, 1_000_000) == 3.0
    for model in ("llama3.2-vision", "llama3.21", "my-model-eu", "my-model:a:b"):
        assert _pattern(model) is None, model
    assert _pattern("gpt-4o:mini") is None
