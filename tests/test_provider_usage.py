"""Synthetic provider-shaped captures. Exercise both wires against independent
cost arithmetic, then check that a later price change cannot rewrite history.
"""

import json
import time
from pathlib import Path

import pytest

from agenticledger.proxy import pricing
from agenticledger.proxy.normalize import CanonicalRequest, normalize_request, normalize_response
from agenticledger.proxy.providers import eventstream
from agenticledger.proxy.reports import build_report, estimate_whatif
from agenticledger.proxy.stream import reconstruct_from_sse

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "provider_usage.json").read_text())
CHAT_COST = (500 * 0.25 + 1500 * 0.025 + 240 * 2) / 1e6
MESSAGES_COST = (80 * 3 + 4000 * 0.30 + 500 * 3.75 + 1000 * 6 + 55 * 15) / 1e6


def _stream(*events):
    # An SSE field may have zero spaces after its colon.
    return "".join(f"data:{json.dumps(e)}\r\n\r\n" for e in events).encode()


@pytest.mark.parametrize("wire,endpoint", [("chat", "chat/completions"), ("responses", "responses")])
def test_openai_and_azure_cache_reasoning_and_model_fallback(wire, endpoint):
    body = FIXTURES[wire]
    if wire == "chat":
        raw = _stream(
            None, {"model": body["model"], "choices": [{"delta": {"content": "OK"}}], "usage": None},
            {"choices": [{"delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 1500}}},
            {"choices": [], "usage": {"completion_tokens": 240,
                                       "completion_tokens_details": {"reasoning_tokens": 230}}},
        )
    else:
        raw = _stream({"type": "response.incomplete", "response": body})
    for path in (f"/v1/{endpoint}", f"/openai/deployments/custom/{endpoint}"):
        azure = "deployments" in path
        req = normalize_request({"input": "Hi"} if azure else {"model": "gpt-5-mini"}, path)
        assert req.provider == ("azure-openai" if azure else "openai")
        assert req.model_id == ("custom" if azure else "gpt-5-mini")
        buffered = normalize_response(body, 10, req.model_id)
        streamed = reconstruct_from_sse(raw, 10, req.model_id, path=path)
        assert buffered == streamed
        assert buffered.cost_usd == CHAT_COST
        assert buffered.tokens_in == 2000 and buffered.cache_read_tokens == 1500
        assert buffered.tokens_out == 240 and buffered.reasoning_tokens == (230 if wire == "chat" else 240)
        evidence = pricing.price_evidence(req, buffered)
        assert evidence["model_id"] == (body["model"] if azure else req.model_id)
        assert evidence["source"] == "builtin" and evidence["pattern"] == "gpt-5-mini"


@pytest.mark.parametrize("wire", ["messages", "invoke", "converse"])
async def test_claude_and_bedrock_ttl_mix_is_counted_once(wire, store):
    body = FIXTURES["converse" if wire == "converse" else "messages"]
    model = "claude-sonnet-4-5"
    if wire == "converse":
        def frame(kind, data):
            return eventstream.encode_frame({":message-type": "event", ":event-type": kind},
                                            json.dumps(data).encode())

        raw = (frame("contentBlockDelta", {"delta": {"text": "OK"}})
               + frame("messageStop", {"stopReason": body["stopReason"]})
               + frame("metadata", {"usage": body["usage"]}))
        path = f"/model/{model}/converse-stream"
    else:
        events = [
            {"type": "message_start", "message": {"usage": {**body["usage"], "output_tokens": 1}}},
            {"type": "message_delta", "usage": None},
            {"type": "message_delta", "delta": {"stop_reason": body["stop_reason"]},
             "usage": {"output_tokens": 55}},
        ]
        if wire == "invoke":
            raw = b"".join(eventstream.encode_chunk(e) for e in events)
            path = f"/model/{model}/invoke-with-response-stream"
        else:
            raw, path = _stream(*events), "/v1/messages"
    req = normalize_request({"model": model, "messages": []}, path)
    buffered = normalize_response(body, 3, req.model_id)
    streamed = reconstruct_from_sse(raw, 3, req.model_id, path=path)
    assert buffered == streamed
    assert buffered.cost_usd == MESSAGES_COST
    assert buffered.cache_write_tokens == 1500 and buffered.cache_write_1h_tokens == 1000
    await store.save("ttl", req, streamed, session_id="test")
    stored = await store.get("ttl")
    assert stored["pricing_evidence"]["usage"]["cache_write_1h"] == 1000
    assert stored["pricing_evidence"]["rates"]["cache_write_1h"] == 6
    assert stored["pricing_evidence"]["convention"] == "anthropic"
    raw = await store.get_report_aggregates(0)
    report = build_report(**raw, days=1)
    assert report["totals"]["cache_write_1h_tokens"] == 1000
    assert report["totals"]["cache_savings_usd"] == pytest.approx(
        (4000 * 2.70 - 500 * 0.75 - 1000 * 3) / 1e6)
    rows = await store.get_token_rows("session_id", "test")
    assert estimate_whatif(rows, model, "anthropic")["delta_usd"] == 0


@pytest.mark.parametrize("cost", [0.00445, 0.0])
def test_gateway_explicit_cost_beats_estimate_on_both_wires(cost):
    body = FIXTURES["gateway"]
    usage = {**body["usage"], "cost": cost}
    req = normalize_request({"model": "gpt-4o"}, "/v1/chat/completions")
    for resp in (normalize_response({**body, "usage": usage}, 1, req.model_id),
                 reconstruct_from_sse(_stream({"usage": usage, "choices": []}), 1, req.model_id)):
        assert resp.cost_usd == cost and resp.cache_write_tokens == 1000
        evidence = pricing.price_evidence(req, resp)
        assert evidence["source"] == "provider_reported" and evidence["rates"] is None


async def test_repricing_records_rates_without_rewriting_existing_prices(store, monkeypatch):
    req = CanonicalRequest(messages=[], model_id="future-model", provider="openai", timestamp=time.time())
    body = {"choices": [], "usage": FIXTURES["chat"]["usage"]}
    unknown = normalize_response(body, 1, req.model_id)
    await store.save("later", req, unknown, session_id="persisted")
    assert (await store.get("later"))["pricing_evidence"]["source"] == "unpriced"
    monkeypatch.setenv("AGENTICLEDGER_PRICING", '{"future-model": [1, 2, 0.1, 0]}')
    pricing._load_overrides()
    assert await store.reprice_unpriced(pricing.compute_cost) == 1
    first = await store.get("later")
    assert first["reasoning_tokens"] == 230 and first["tokens_out"] == 240
    evidence = first["pricing_evidence"]
    assert evidence["source"] == "override" and evidence["usage"]["reasoning"] == 230
    assert evidence["cost_usd"] == first["cost_usd"] == (500 + 150 + 480) / 1e6
    monkeypatch.setenv("AGENTICLEDGER_PRICING", '{"future-model": [5, 6]}')
    pricing._load_overrides()
    assert await store.reprice_unpriced(pricing.compute_cost) == 0
    assert (await store.get_session("persisted"))[0]["pricing_evidence"] == evidence


def test_no_usage_unknown_price_and_zero_cost_are_distinct():
    req = normalize_request({"model": "gpt-4o"}, "/v1/chat/completions")
    absent = normalize_response({"choices": [{"message": {"content": "OK"}}], "usage": None}, 1, req.model_id)
    assert absent.content == "OK" and absent.cost_usd is None
    assert pricing.price_evidence(req, absent)["source"] == "missing_usage"
    zero = normalize_response({"choices": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0}},
                              1, req.model_id)
    assert zero.cost_usd == 0 and pricing.price_evidence(req, zero)["source"] == "builtin"
    report = build_report([], [{"provider": "openai", "model_id": "future-model",
                                "tokens_in": 500, "cache_read_tokens": 300}], [], 1)
    assert report["models"][0]["cache_savings_usd"] is report["totals"]["cache_savings_usd"] is None


@pytest.mark.parametrize(("model", "cached"), [
    ("gpt-4.1", 0.50), ("gpt-4.1-mini", 0.10), ("gpt-4.1-nano", 0.025),
    ("gpt-5", 0.125), ("gpt-5-mini", 0.025), ("gpt-5-nano", 0.005),
    ("gpt-5.2", 0.175), ("gpt-5.4", 0.25), ("gpt-5.4-mini", 0.075), ("gpt-5.4-nano", 0.02),
    ("o3", 0.50), ("o1-mini", 0.55), ("o4-mini", 0.275),
])
def test_openai_standard_cached_input_rates(model, cached):
    assert pricing.compute_cost(model, 1_000_000, 0, cache_read_tokens=1_000_000) == cached


def test_priced_writes_do_not_double_charge_openai_input(monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_PRICING", '{"write-priced": [1, 2, 0.1, 1.25]}')
    pricing._load_overrides()
    assert pricing.compute_cost("write-priced", 1000, 20, 100, 200, "openai") == (
        700 + 100 * 0.1 + 200 * 1.25 + 20 * 2) / 1e6


def test_claude_cache_on_openai_wire_uses_model_rates_and_inclusive_totals():
    model = "gateway/anthropic/claude-sonnet-4"
    usage = {"prompt_tokens": 5580, "completion_tokens": 55,
             "prompt_tokens_details": {"cached_tokens": 4000, "cache_write_tokens": 1500},
             "cache_creation": {"ephemeral_1h_input_tokens": 1000}}
    body = {"choices": [], "model": model, "usage": usage}
    req = normalize_request({"model": model, "messages": []}, "v1/chat/completions")
    for resp in (normalize_response(body, 1, model), reconstruct_from_sse(_stream(body), 1, model)):
        assert resp.cost_usd == pytest.approx(MESSAGES_COST)
        evidence = pricing.price_evidence(req, resp)
        assert evidence["rates"]["cache_read"] == pytest.approx(0.30)
        assert evidence["rates"]["cache_write"] == 3.75
        assert evidence["rates"]["cache_write_1h"] == 6
