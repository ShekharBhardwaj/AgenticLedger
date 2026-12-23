"""Streamed calls: asking for usage, keeping the client's stream as asked,
and what a call counts for when the provider reports no usage at all.

The upstream is simulated. Nothing here reaches a network.
"""
import json
import runpy
from unittest.mock import Mock

import httpx2 as httpx
import pytest

from agenticledger import config
from agenticledger.proxy import alerts as alerts_module
from agenticledger.proxy import app as app_module
from agenticledger.proxy.alerts import AlertConfig, check_and_fire
from agenticledger.proxy.export import build_export
from agenticledger.proxy.normalize import CanonicalRequest, CanonicalResponse
from agenticledger.proxy.pricing import compute_cost
from agenticledger.proxy.providers.openai import UsageChunkFilter, with_stream_usage
from agenticledger.proxy.reports import build_report, digest_text
from agenticledger.proxy.reservations import estimate_call_cost, estimate_missing_usage_cost
from agenticledger.proxy.steps import build_steps

from .conftest import sse, stream_response

CHAT = "/v1/chat/completions"
AZURE = "/openai/deployments/gpt-4o/chat/completions?api-version=2024-10-21"
BODY = {"model": "gpt-4o", "messages": [], "stream": True}
CONTENT = {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
USAGE = {"choices": [], "usage": {"prompt_tokens": 500000, "completion_tokens": 1}}
NO_USAGE = sse(CONTENT)


def _explain(client, response):
    return client.get(f"/explain/{response.headers['x-agenticledger-action-id']}").json()


def _raw(body):
    return json.dumps(body).encode()


def _post(client, body, path=CHAT, **headers):
    return client.post(path, content=_raw(body),
                       headers={"content-type": "application/json", **headers})


# ── Asking for usage ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [CHAT, AZURE])
@pytest.mark.parametrize("options,sent", [
    (None, {"include_usage": True}),
    ({}, {"include_usage": True}),
    ({"include_obfuscation": False}, {"include_obfuscation": False, "include_usage": True}),
])
def test_usage_is_requested_when_the_client_left_it_open(proxy, path, options, sent):
    client = proxy(handler=stream_response(sse(CONTENT, USAGE)), budget_daily=1.0,
                   upstream_url="https://my-resource.openai.azure.com" if path == AZURE else "http://upstream.test")
    body = dict(BODY) if options is None else dict(BODY, stream_options=options)
    first = _post(client, body, path)
    assert first.status_code == 200
    assert client.upstream.last_json()["stream_options"] == sent
    # The usage that came back is the recorded cost, and it counts.
    row = _explain(client, first)
    assert row["cost_usd"] == pytest.approx(1.25001) and row["budget_estimate_usd"] is None
    assert _post(client, body, path).status_code == 429
    assert len(client.upstream.requests) == 1


@pytest.mark.parametrize("options", [
    {"include_usage": True}, {"include_usage": False}, {"include_usage": None},
    {"include_usage": False, "include_obfuscation": False},
    "yes", ["include_usage"], 1, False,
])
def test_an_explicit_or_malformed_choice_goes_out_exactly_as_sent(proxy, options):
    client = proxy(handler=stream_response(NO_USAGE))
    body = dict(BODY, stream_options=options)
    assert _post(client, body).status_code == 200
    assert client.upstream.last_request.content == _raw(body)
    assert with_stream_usage(body) is body


def test_the_setting_turns_the_request_off(proxy):
    client = proxy(handler=stream_response(NO_USAGE), stream_usage=False)
    assert _post(client, BODY).status_code == 200
    assert client.upstream.last_request.content == _raw(BODY)
    row = next(r for r in client.get("/api/settings").json()["rows"] if r["label"] == "stream usage")
    assert row["value"] == "off" and row["config_key"] == "proxy.stream_usage"
    assert row["env"] == "AGENTICLEDGER_STREAM_USAGE"


@pytest.mark.parametrize("value,expected", [
    (None, "on"), ("on", "on"), ("true", "on"), ("off", "off"), ("false", "off"), ("0", "off"),
    ("No", "off"), ("keep", "keep"), ("Keep", "keep")])
def test_the_setting_is_read_from_the_environment_and_the_config_file(monkeypatch, tmp_path, value, expected):
    import uvicorn

    from agenticledger.proxy import cluster, listeners

    assert config._KEY_MAP["proxy"]["stream_usage"] == "AGENTICLEDGER_STREAM_USAGE"
    monkeypatch.setenv("AGENTICLEDGER_DSN", f"sqlite:///{tmp_path / 'x.db'}")
    monkeypatch.delenv("AGENTICLEDGER_STREAM_USAGE", raising=False)
    if value is not None:
        monkeypatch.setenv("AGENTICLEDGER_STREAM_USAGE", value)
    monkeypatch.setattr(uvicorn, "run", Mock())
    monkeypatch.setattr(listeners, "install_log_filters", lambda: None)
    monkeypatch.setattr(cluster, "serve", Mock())
    runpy.run_module("agenticledger.proxy.__main__", run_name="__main__")
    assert cluster.serve.call_args.kwargs["stream_usage"] == expected


# ── An upstream that turns the option down ───────────────────────────────────

def _strict(status):
    def upstream(request):
        if "stream_options" in json.loads(request.content):
            return httpx.Response(status, json={"error": {"message": "Unrecognized request argument: stream_options"}})
        return stream_response(NO_USAGE)
    return upstream


@pytest.mark.parametrize("status", [400, 404, 415, 422, 501])
def test_a_refused_request_is_resent_as_the_client_wrote_it(proxy, status):
    client = proxy(handler=_strict(status))
    first = _post(client, BODY)
    assert first.status_code == 200 and first.content == NO_USAGE
    sent = [r.content for r in client.upstream.requests]
    assert len(sent) == 2 and "stream_options" in json.loads(sent[0]) and sent[1] == _raw(BODY)
    # One record, for the answer the client got.
    assert _explain(client, first)["status_code"] == 200
    # The upstream is remembered: later calls go straight through, once.
    second = _post(client, BODY)
    assert second.status_code == 200
    assert [r.content for r in client.upstream.requests[2:]] == [_raw(BODY)]


def test_a_refusal_on_a_routed_call_is_resent_too(proxy):
    rule = dict(provider="openai", model="desk", targets={"gpt-4o-mini": 1})
    client = proxy(handler=_strict(400), gateway_config={"routes": [rule]})
    body = dict(BODY, model="desk")
    assert _post(client, body, authorization="Bearer test").status_code == 200
    first, second = (json.loads(r.content) for r in client.upstream.requests)
    assert first["stream_options"] == {"include_usage": True} and "stream_options" not in second
    assert first["model"] == second["model"] == "gpt-4o-mini"
    assert _post(client, body, authorization="Bearer test").status_code == 200
    assert "stream_options" not in client.upstream.last_json() and len(client.upstream.requests) == 3


# 403 and 500 are what a company gateway with a strict request policy answers.
# They are also what a passing fault looks like, so it takes two in a row
# before the upstream is remembered.
@pytest.mark.parametrize("status", [403, 500])
def test_a_strict_gateway_is_served_and_remembered_after_two_refusals(proxy, status):
    client = proxy(handler=_strict(status))
    for _ in range(2):
        answer = _post(client, BODY)
        assert answer.status_code == 200 and answer.content == NO_USAGE
    sent = [r.content for r in client.upstream.requests]
    assert len(sent) == 4 and sent[1] == sent[3] == _raw(BODY)
    assert "stream_options" in json.loads(sent[0]) and "stream_options" in json.loads(sent[2])
    assert _post(client, BODY).status_code == 200
    assert [r.content for r in client.upstream.requests[4:]] == [_raw(BODY)]


@pytest.mark.parametrize("status", [403, 500])
def test_one_passing_fault_does_not_switch_usage_off(proxy, status):
    """A single 500 on the first call must not cost exact usage for every
    later call to that model."""
    answers = iter([httpx.Response(status, json={"error": {"message": "try again"}})])

    def upstream(request):
        return next(answers, None) or stream_response(sse(CONTENT, USAGE))

    client = proxy(handler=upstream)
    assert _post(client, BODY).status_code == 200
    assert not client.app.state.stream_usage_refused
    for _ in range(3):
        assert _post(client, BODY).status_code == 200
        assert client.upstream.last_json()["stream_options"] == {"include_usage": True}
    assert len(client.upstream.requests) == 5
    assert not client.app.state.stream_usage_refused and not client.app.state.stream_usage_doubt


@pytest.mark.parametrize("status", [400, 403, 500])
def test_an_upstream_that_fails_either_way_is_not_sent_every_call_twice(proxy, status):
    client = proxy(handler=httpx.Response(status, json={"error": {"message": "no"}}))
    for _ in range(4):
        assert _post(client, BODY).status_code == status
    # Twice for the first call, once for each call after it.
    assert len(client.upstream.requests) == 5
    assert [r.content for r in client.upstream.requests[2:]] == [_raw(BODY)] * 3
    # Healthy again: that call goes out as written, and the one after asks.
    client.upstream.set(stream_response(sse(CONTENT, USAGE)))
    assert _post(client, BODY).status_code == 200
    assert "stream_options" not in client.upstream.last_json()
    assert _post(client, BODY).status_code == 200
    assert client.upstream.last_json()["stream_options"] == {"include_usage": True}


# Statuses a request field cannot cause: a resend would only double the load.
@pytest.mark.parametrize("status", [401, 402, 407, 408, 413, 429, 502, 503, 504, 524, 529])
def test_failures_the_option_cannot_cause_are_relayed_without_a_second_attempt(proxy, status):
    client = proxy(handler=httpx.Response(status, json={"error": {"message": "no"}}))
    assert _post(client, BODY).status_code == status
    assert len(client.upstream.requests) == 1


def test_a_request_that_fails_either_way_is_not_blamed_on_the_option(proxy):
    client = proxy(handler=httpx.Response(400, json={"error": {"message": "messages is empty"}}))
    response = _post(client, BODY)
    # The client sees what its own request produces, and nothing is remembered.
    assert response.status_code == 400 and "messages is empty" in response.text
    assert client.upstream.requests[1].content == _raw(BODY) and len(client.upstream.requests) == 2
    assert not client.app.state.stream_usage_refused
    client.upstream.set(stream_response(sse(CONTENT, USAGE)))
    # The call after a double failure goes out once, as written. Then the
    # ledger asks again.
    assert _post(client, BODY).status_code == 200 and _post(client, BODY).status_code == 200
    assert client.upstream.last_json()["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("status", [403, 500])
def test_an_upstream_that_took_the_option_before_is_not_sent_a_failure_twice(proxy, status):
    client = proxy(handler=stream_response(sse(CONTENT, USAGE)))
    assert _post(client, BODY).status_code == 200
    client.upstream.set(httpx.Response(status, json={"error": {"message": "no"}}))
    assert _post(client, BODY).status_code == status
    assert len(client.upstream.requests) == 2


# ── The client sees the stream it asked for ──────────────────────────────────

@pytest.mark.parametrize("path", [CHAT, AZURE])
def test_the_added_usage_event_stays_out_of_the_clients_stream(proxy, path):
    client = proxy(handler=httpx.Response(
        200, content=sse(CONTENT, USAGE),
        headers={"content-type": "text/event-stream", "content-length": str(len(sse(CONTENT, USAGE)))}),
        upstream_url="https://my-resource.openai.azure.com" if path == AZURE else "http://upstream.test")
    response = _post(client, BODY, path)
    assert response.content == NO_USAGE
    assert int(response.headers.get("content-length", len(NO_USAGE))) == len(NO_USAGE)
    # Still captured for the ledger.
    row = _explain(client, response)
    assert row["tokens_in"] == 500000 and row["cost_usd"] == pytest.approx(1.25001)


@pytest.mark.parametrize("options", [{"include_usage": True}, {"include_usage": False}])
def test_a_client_that_chose_for_itself_gets_the_stream_untouched(proxy, options):
    client = proxy(handler=stream_response(sse(CONTENT, USAGE)))
    assert _post(client, dict(BODY, stream_options=options)).content == sse(CONTENT, USAGE)


def test_a_stream_that_is_not_sse_is_relayed_untouched(proxy):
    # Looks like the usage event, but the upstream says it is not an event stream.
    data = sse(CONTENT, USAGE)
    client = proxy(handler=httpx.Response(200, content=data, headers={"content-type": "application/json"}))
    assert _post(client, BODY).content == data


@pytest.mark.parametrize("mode,relayed", [("on", NO_USAGE), ("keep", sse(CONTENT, USAGE)),
                                          ("off", sse(CONTENT, USAGE))])
def test_an_upstream_that_always_sends_usage(proxy, mode, relayed):
    """Some gateways send the usage event whether asked or not, and their
    clients read it. `keep` asks for usage and relays the stream as it is."""
    client = proxy(handler=stream_response(sse(CONTENT, USAGE)), stream_usage=mode)
    response = _post(client, BODY)
    assert response.content == relayed
    assert ("stream_options" in client.upstream.last_json()) is (mode != "off")
    assert _explain(client, response)["tokens_in"] == 500000
    row = next(r for r in client.get("/api/settings").json()["rows"] if r["label"] == "stream usage")
    assert row["value"] == mode


def test_a_stream_that_ends_without_a_line_end_reaches_the_client_whole(proxy):
    data = sse(CONTENT, USAGE)[:-len(b"data: [DONE]\n\n")] + b"data: [DONE]"
    client = proxy(handler=stream_response(data))
    assert _post(client, BODY).content == sse(CONTENT)[:-2]


def test_an_upstream_known_to_take_the_option_is_not_asked_twice(proxy):
    """Once an upstream has answered a request that carried the option, a
    later 4xx is about the request itself. It is relayed, not sent again."""
    client = proxy(handler=stream_response(sse(CONTENT, USAGE)))
    assert _post(client, BODY).status_code == 200
    client.upstream.set(httpx.Response(400, json={"error": {"code": "content_filter"}}))
    for _ in range(3):
        assert _post(client, BODY).status_code == 400
    assert len(client.upstream.requests) == 4
    assert all("stream_options" in json.loads(r.content) for r in client.upstream.requests)


def test_the_first_refused_answer_is_closed_and_the_record_shows_what_was_sent(proxy, monkeypatch):
    closed = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error": {"message": "Unrecognized request argument: stream_options"}}'

        async def aclose(self):
            closed.append("first answer closed")

    def upstream(request):
        if "stream_options" in json.loads(request.content):
            return httpx.Response(400, stream=Body())
        closed.append("second request sent")
        return stream_response(NO_USAGE)

    client = proxy(handler=upstream)
    assert _post(client, BODY).status_code == 200
    assert closed == ["first answer closed", "second request sent"]
    # Only so many upstreams are remembered.
    monkeypatch.setattr(app_module, "_USAGE_UPSTREAMS_REMEMBERED", 0)
    client = proxy(handler=upstream)
    assert _post(client, BODY).status_code == 200
    assert not client.app.state.stream_usage_refused


def test_the_record_of_a_routed_call_names_the_model_that_was_sent(proxy):
    rule = dict(provider="openai", model="desk", targets={"gpt-4o-mini": 1})
    client = proxy(handler=stream_response(sse(CONTENT, USAGE)), gateway_config={"routes": [rule]})
    response = _post(client, dict(BODY, model="desk"), authorization="Bearer test")
    assert client.upstream.last_json()["model"] == "gpt-4o-mini"
    assert _explain(client, response)["model_id"] == "gpt-4o-mini"


def _event(payload, end="\n\n"):
    return f"data: {payload if isinstance(payload, str) else json.dumps(payload)}{end}".encode()


_KEPT = [
    _event(CONTENT),
    b": keep-alive\n\n",
    _event({"choices": [], "prompt_filter_results": [{"prompt_index": 0}]}),   # Azure's first event
    _event({"choices": [], "usage": None}),
    _event(dict(CONTENT, usage={"prompt_tokens": 1, "completion_tokens": 1})),  # usage riding on content
    _event('{"choices": [], "usage": {'),                                       # not JSON
    b"event: note\ndata: {\"usage\": {}}\n\n",
]


@pytest.mark.parametrize("end", ["\n\n", "\r\n\r\n", "\r\r", "\n\r\n"])
@pytest.mark.parametrize("size", [1, 2, 3, 5, 17, 4096])
def test_filter_removes_only_the_usage_event_however_the_bytes_arrive(end, size):
    kept = [e.replace(b"\n\n", end.encode()) for e in _KEPT]
    usage = _event(USAGE, end)
    done = _event("[DONE]", end)
    stream = b"".join(kept[:3]) + usage + b"".join(kept[3:]) + usage + done
    expected = b"".join(kept) + done
    relay = UsageChunkFilter()
    out = b"".join(relay.feed(stream[i:i + size]) for i in range(0, len(stream), size)) + relay.flush()
    assert out == expected


def test_filter_relays_each_line_at_once_without_blank_lines_between_events():
    """A gateway that writes one data line per newline, with no blank line
    between events, was held back until the stream ended."""
    lines = [_event(CONTENT, "\n"), _event(CONTENT, "\n"), _event(USAGE, "\n"), _event("[DONE]", "\n")]
    stream = b"".join(lines)
    relay = UsageChunkFilter()
    out = [relay.feed(stream[i:i + 40]) for i in range(0, len(stream), 40)]
    assert b"".join(out) + relay.flush() == lines[0] + lines[1] + lines[3]
    # The first line is out as soon as its newline has been read.
    done = next(i for i, piece in enumerate(out) if piece)
    assert done == (len(lines[0]) - 1) // 40
    relay = UsageChunkFilter()
    assert relay.feed(lines[0]) == lines[0]


def test_filter_handles_an_unterminated_tail_and_gives_up_on_a_huge_event():
    relay = UsageChunkFilter()
    assert relay.feed(_event(CONTENT) + b"data: [DO") == _event(CONTENT)
    assert relay.flush() == b"data: [DO"
    relay = UsageChunkFilter()
    assert relay.feed(_event(USAGE)[:-2]) == b"" and relay.flush() == b""
    relay = UsageChunkFilter()
    big = b"data: " + b"x" * (UsageChunkFilter._GIVE_UP + 1)
    assert relay.feed(big) == big and relay.feed(_event(USAGE)) == _event(USAGE)


def test_an_inline_image_is_not_counted_as_prompt_text(proxy):
    """A base64 image is a few hundred tokens to the provider. At four
    characters per token a 1 MB picture was booked at $0.62."""
    from agenticledger.proxy.reservations import INLINE_ATTACHMENT_TOKENS, estimate_input_tokens

    picture = "data:image/png;base64," + "A" * 1_000_000
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": picture}}]}]
    client = proxy(handler=stream_response(NO_USAGE), budget_daily=50.0)
    body = {"model": "gpt-4o", "stream": True, "max_tokens": 50, "messages": messages,
            "stream_options": {"include_usage": False}}
    row = _explain(client, _post(client, body))
    assert 0 < row["budget_estimate_usd"] < 0.005
    text_only = [{"role": "user", "content": [messages[0]["content"][0],
                                               {"type": "image_url", "image_url": {"url": ""}}]}]
    req = CanonicalRequest(messages=messages, timestamp=0, model_id="gpt-4o", provider="openai")
    plain = CanonicalRequest(messages=text_only, timestamp=0, model_id="gpt-4o", provider="openai")
    assert abs(estimate_input_tokens(req) - estimate_input_tokens(plain) - INLINE_ATTACHMENT_TOKENS) <= 1
    # Claude and Responses shapes, and a link, which is not an attachment.
    for part, attachments in [
        ({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD" * 300}}, 1),
        ({"type": "input_image", "image_url": picture}, 1),
        ({"type": "input_file", "file_data": "JVBERi0x" * 200}, 1),
        ({"type": "image_url", "image_url": {"url": "https://example.com/" + "a" * 600}}, 0),
        ({"type": "text", "text": "data: " + "word " * 300}, 0),
    ]:
        req.messages = [{"role": "user", "content": [part]}]
        plain.messages = [{"role": "user", "content": []}]
        extra = estimate_input_tokens(req) - estimate_input_tokens(plain)
        assert (extra >= INLINE_ATTACHMENT_TOKENS) is bool(attachments), part["type"]
        assert extra < 2 * INLINE_ATTACHMENT_TOKENS, part["type"]


def test_text_is_still_counted_at_four_characters_per_token():
    from agenticledger.proxy.reservations import estimate_input_tokens

    messages = [{"role": "user", "content": "x" * 4000},
                {"role": "assistant", "content": [{"type": "tool_use", "input": {"q": "y" * 400, "n": 3}}]}]
    req = CanonicalRequest(messages=messages, timestamp=0, model_id="gpt-4o", provider="openai",
                           system_prompt="s" * 40, tools=[{"name": "t" * 36}])
    expected = (len(json.dumps(messages)) + 40 + len(json.dumps(req.tools))) // 4
    assert abs(estimate_input_tokens(req) - expected) <= 3


def test_visible_thinking_is_part_of_the_estimate():
    req = CanonicalRequest(messages=[], timestamp=0, model_id="gpt-4o", provider="openai")
    resp = CanonicalResponse(content="", tool_calls=None, stop_reason=None, tokens_in=None,
                             tokens_out=None, latency_ms=1, thinking="t" * 4000)
    assert estimate_missing_usage_cost(req, resp, 1.0) == pytest.approx(compute_cost("gpt-4o", 0, 1000))


# ── No usage reported: what the call counts for ──────────────────────────────

def test_estimate_follows_the_reply_not_max_tokens(proxy):
    client = proxy(handler=stream_response(NO_USAGE), budget_daily=5.0)
    body = {"model": "anthropic/claude-sonnet-4.5", "stream": True, "max_tokens": 64000,
            "messages": [{"role": "user", "content": "x" * 400}]}
    reserved = estimate_call_cost(app_module.normalize_request(body, "v1/chat/completions"))
    assert reserved > 0.9
    response = _post(client, body)
    row = _explain(client, response)
    tokens_in = len(json.dumps(body["messages"])) // 4
    assert row["budget_estimate_usd"] == pytest.approx(
        compute_cost("anthropic/claude-sonnet-4.5", tokens_in, 1, provider="openai"))
    assert 0 < row["budget_estimate_usd"] < 0.001
    # An estimate is never stored as a recorded cost.
    assert row["cost_usd"] is None and row["pricing_evidence"]["source"] == "missing_usage"
    # Seven such calls used to lock a $5 budget. They no longer come close.
    for _ in range(8):
        assert _post(client, body).status_code == 200


def test_estimate_never_exceeds_the_reservation():
    req = CanonicalRequest(messages=[], timestamp=0, model_id="gpt-4o", provider="openai", max_tokens=1)
    resp = CanonicalResponse(content="word " * 400, tool_calls=[{"name": "f", "arguments": "{}"}],
                             stop_reason=None, tokens_in=None, tokens_out=None, latency_ms=1, thinking="hm")
    cap = estimate_call_cost(req)
    assert estimate_missing_usage_cost(req, resp, cap) == cap == pytest.approx(0.00001)
    chars = 2000 + 2 + len(json.dumps(resp.tool_calls))
    assert estimate_missing_usage_cost(req, resp, 1.0) == pytest.approx(compute_cost("gpt-4o", 0, -(-chars // 4)))
    req.model_id = "no-such-model"
    assert estimate_missing_usage_cost(req, resp, 1.0) is None


_RESPONSES = (b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n')
_MESSAGES = (b'event: content_block_delta\n'
             b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n')
_WIRES = [
    ("/v1/chat/completions", dict(BODY, max_tokens=1000), NO_USAGE),
    ("/v1/responses", {"model": "gpt-4o", "input": "hi", "stream": True, "max_output_tokens": 1000}, _RESPONSES),
    ("/v1/completions", {"model": "gpt-4o", "prompt": "hi", "stream": True, "max_tokens": 1000},
     sse({"choices": [{"text": "ok", "finish_reason": "stop"}]})),
    ("/v1/messages", {"model": "claude-sonnet-4-5", "max_tokens": 1000, "stream": True,
                      "messages": [{"role": "user", "content": "hi"}]}, _MESSAGES),
]


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("path,body,stream", _WIRES)
def test_a_stream_with_no_usage_counts_toward_the_budget_on_every_wire(
        proxy, monkeypatch, path, body, stream, shared):
    monkeypatch.setattr(app_module, "_CAPTURED_PATHS", app_module._CAPTURED_PATHS | {"v1/completions"})
    # A shared budget needs room for the whole reservation before the call;
    # the per-process wall lets the call that crosses the line through.
    reserved = estimate_call_cost(app_module.normalize_request(body, path.lstrip("/")))
    client = proxy(handler=stream_response(stream), budget_daily=reserved if shared else 0.00001,
                   governance_config={"shared_budgets": shared})
    first = _post(client, body, path)
    assert first.status_code == 200
    row = _explain(client, first)
    assert row["cost_usd"] is None and 0 < row["budget_estimate_usd"] < 0.001

    async def spend():
        store = client.app.state.store
        return await store.get_period_cost(0), await store.get_estimated_cost(0)

    total, estimated = client.portal.call(spend)
    assert total == estimated == pytest.approx(row["budget_estimate_usd"])
    assert _post(client, body, path).status_code == 429
    assert len(client.upstream.requests) == 1
    assert client.app.state.reservations.empty()


def test_an_answer_with_no_usage_counts_when_it_is_not_streamed(proxy):
    answer = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
    client = proxy(handler=httpx.Response(200, json=answer), budget_daily=0.00001)
    body = {"model": "gpt-4o", "messages": []}
    assert _explain(client, _post(client, body))["budget_estimate_usd"] == pytest.approx(0.00001)
    assert _post(client, body).status_code == 429


def test_no_estimate_without_a_wall_and_none_for_a_failed_call(proxy):
    client = proxy(handler=stream_response(NO_USAGE))
    assert _explain(client, _post(client, BODY))["budget_estimate_usd"] is None
    client = proxy(handler=httpx.Response(500, json={"error": {"message": "down"}}), budget_daily=1.0)
    assert _explain(client, _post(client, BODY))["budget_estimate_usd"] is None


def test_a_stream_too_large_to_keep_counts_for_its_reservation(proxy):
    data = sse(*[{"choices": [{"delta": {"content": "word " * 20}}]}] * 4)
    client = proxy(handler=stream_response(data), relay_max_bytes=256, budget_daily=5.0)
    body = dict(BODY, max_tokens=1000)
    response = _post(client, body)
    assert response.content == data
    row = _explain(client, response)
    assert row["error_detail"].startswith("partial:") and row["cost_usd"] is None
    assert row["budget_estimate_usd"] == pytest.approx(0.01)   # 1000 output tokens at gpt-4o's rate


@pytest.mark.parametrize("policy,statuses,calls", [("allow", [200, 200, 200], 3), ("refuse", [429, 429, 429], 0)])
def test_an_unpriced_model_follows_the_unpriced_policy(proxy, policy, statuses, calls):
    client = proxy(handler=stream_response(NO_USAGE), budget_daily=0.00001, budget_unpriced=policy)
    body = dict(BODY, model="mystery-model-9")
    responses = [_post(client, body) for _ in statuses]
    assert [r.status_code for r in responses] == statuses
    assert len(client.upstream.requests) == calls
    setting = next(r for r in client.get("/api/settings").json()["rows"] if r["label"] == "unpriced models")
    if policy == "allow":
        # No price means no estimate: the call is recorded as unpriced and not counted.
        row = _explain(client, responses[0])
        assert row["cost_usd"] is None and row["budget_estimate_usd"] is None
        # The page where budgets are read says how many calls went uncounted.
        assert "Today 3 calls on models with no price were not counted" in setting["means"]
    else:
        assert "AGENTICLEDGER_BUDGET_UNPRICED" in responses[0].json()["error"]["message"]
        assert "not counted toward" not in setting["means"]


# ── One number everywhere ────────────────────────────────────────────────────

def test_the_report_shows_the_spend_the_wall_enforces(proxy):
    client = proxy(handler=stream_response(NO_USAGE))
    card = client.post("/api/tokens", json={"name": "team-a", "role": "ingest", "budget_daily": 0.00002}).json()["token"]
    headers = {"x-agenticledger-ingest-key": card, "x-agenticledger-session-id": "s-est",
               "x-agenticledger-run-id": "r-est", "x-agenticledger-agent-name": "bot"}
    statuses = [_post(client, BODY, **headers).status_code for _ in range(4)]
    assert statuses == [200, 200, 429, 429]
    refusal = _post(client, BODY, **headers).json()["error"]["message"]
    assert "Team daily budget" in refusal and "includes estimate" in refusal

    async def enforced():
        return await client.app.state.store.get_team_cost("team-a", 0)

    spent = client.portal.call(enforced)
    assert spent == pytest.approx(0.00002)

    report = client.get("/api/reports?days=1").json()
    team, = report["teams"]
    assert team["cost_usd"] == team["estimated_cost_usd"] == pytest.approx(spent)
    assert team["spent_today"] == pytest.approx(spent, abs=1e-4)
    assert team["spent_today_estimated_usd"] == team["spent_today"]
    assert team["over_budget"] is True and team["unpriced_calls"] == 0
    assert report["totals"]["total_cost_usd"] == report["totals"]["estimated_cost_usd"] == pytest.approx(spent)
    assert report["totals"]["unpriced_calls"] == 0
    for group in ("daily", "models", "agents"):
        row, = report[group]
        assert row["cost_usd"] == row["estimated_cost_usd"] == pytest.approx(spent), group
    assert "(includes estimate)" in digest_text(report)

    session, = client.get("/api/sessions").json()
    assert session["total_cost_usd"] == session["estimated_cost_usd"] == pytest.approx(spent)
    assert session["unpriced_calls"] == 0
    run = client.get("/api/runs/r-est").json()
    assert run["total_cost_usd"] == run["estimated_cost_usd"] == pytest.approx(spent)
    assert run["burn_last_hour_usd"] == pytest.approx(spent)
    listed, = client.get("/api/runs").json()
    assert listed["total_cost_usd"] == listed["estimated_cost_usd"] == pytest.approx(spent)
    csv_rows = client.get("/api/reports.csv?days=1").text.splitlines()
    assert csv_rows[0].endswith(",estimated_cost_usd") and csv_rows[1].endswith(",2e-05")


def test_recorded_cost_is_never_counted_as_estimate(proxy):
    client = proxy(handler=stream_response(sse(CONTENT, USAGE)), budget_daily=100.0)
    _post(client, BODY, **{"x-agenticledger-session-id": "s-real"})
    session, = client.get("/api/sessions").json()
    assert session["total_cost_usd"] == pytest.approx(1.25001) and session["estimated_cost_usd"] == 0
    totals = client.get("/api/reports?days=1").json()["totals"]
    assert totals["estimated_cost_usd"] == 0 and "includes estimate" not in digest_text(
        client.get("/api/reports?days=1").json())


def test_the_run_ceiling_counts_estimates(proxy):
    client = proxy(handler=stream_response(NO_USAGE))
    headers = {"x-agenticledger-run-id": "capped", "x-agenticledger-session-id": "c-1"}
    client.put("/api/labels/run/capped", json={"budget_usd": 0.00002})
    statuses = [_post(client, BODY, **headers).status_code for _ in range(3)]
    assert statuses == [200, 200, 429]
    message = _post(client, BODY, **headers).json()["error"]["message"]
    assert "cost ceiling" in message and "includes estimate" in message


async def test_the_daily_spend_alert_counts_estimates(store, monkeypatch):
    sent = []

    async def collect(url, payload):
        sent.append(payload)

    monkeypatch.setattr(alerts_module, "_fire", collect)
    req = CanonicalRequest(messages=[], timestamp=__import__("time").time(), model_id="gpt-4o", provider="openai")
    resp = CanonicalResponse(content="ok", tool_calls=None, stop_reason="stop",
                             tokens_in=None, tokens_out=None, latency_ms=1)
    await store.save("est-1", req, resp, session_id="s", status_code=200, budget_estimate_usd=6.0)
    assert await store.get_estimated_cost(0, "session", "s") == 6.0
    assert await store.get_estimated_cost(0, "session", "other") == 0
    alert_config = AlertConfig(webhook_url="https://hooks.example.test/alert", cost_per_call=None,
                               latency_ms=None, error_rate=None, daily_spend=5.0)
    await check_and_fire(alert_config, store, resp, action_id="cur", session_id="s",
                         agent_name="a", status_code=200)
    alert, = [a for a in sent if a["type"] == "daily_spend"]
    assert alert["value"] == 6.0 and alert["estimated"] == 6.0
    assert "Daily spend $6.0000 (includes estimate $6.0000)" in alert["message"]


def test_exports_and_step_summaries_name_the_estimated_part():
    calls = [
        {"action_id": "a", "timestamp": "2026-01-01T00:00:00+00:00", "model_id": "gpt-4o", "status_code": 200,
         "cost_usd": 0.5},
        {"action_id": "b", "timestamp": "2026-01-01T00:00:01+00:00", "model_id": "gpt-4o", "status_code": 200,
         "cost_usd": None, "budget_estimate_usd": 0.25},
        {"action_id": "c", "timestamp": "2026-01-01T00:00:02+00:00", "model_id": "gpt-4o", "status_code": 200,
         "cost_usd": None},
    ]
    session = build_export("s", calls)["session"]
    assert session["total_cost_usd"] == 0.75 and session["estimated_cost_usd"] == 0.25
    assert session["unpriced_calls"] == 1
    summary = build_steps([dict(c, session_id="s", latency_ms=1.0, messages=[]) for c in calls], [], [])["summary"]
    assert summary["cost_usd"] == 0.75 and summary["estimated_cost_usd"] == 0.25
    assert summary["unpriced_calls"] == 1
    report = build_report([{"cost_usd": 0.75, "estimated_cost_usd": 0.25, "call_count": 3}], [], [], 1)
    assert report["totals"]["total_cost_usd"] == 0.75 and report["totals"]["estimated_cost_usd"] == 0.25


@pytest.mark.parametrize("wall,header,words", [
    ("budget_session", "x-agenticledger-session-id", "Session budget"),
    ("budget_agent", "x-agenticledger-agent-name", "Agent daily budget"),
    ("budget_user", "x-agenticledger-user-id", "User daily budget"),
    ("budget_daily", "x-agenticledger-session-id", "Daily budget"),
])
def test_every_refusal_that_quotes_spend_names_the_estimated_part(proxy, wall, header, words):
    client = proxy(handler=stream_response(NO_USAGE), **{wall: 0.00002})
    headers = {header: "one"}
    assert [_post(client, BODY, **headers).status_code for _ in range(3)] == [200, 200, 429]
    message = _post(client, BODY, **headers).json()["error"]["message"]
    assert words in message and "current spend: $0.0000, includes estimate $0.0000)" in message
    # Someone else's estimate is not quoted for this key.
    if wall != "budget_daily":
        client = proxy(handler=stream_response(NO_USAGE), **{wall: 0.00002})
        assert _post(client, BODY, **{header: "other"}).status_code == 200
        client.upstream.set(stream_response(sse(CONTENT, USAGE)))
        assert _post(client, BODY, **headers).status_code == 200
        message = _post(client, BODY, **headers).json()["error"]["message"]
        assert words in message and "includes estimate" not in message


def test_the_ceiling_warning_and_run_notifications_name_the_estimated_part(proxy):
    fired = []

    async def collect(url, payload):
        fired.append(payload)
        return True, None

    client = proxy(handler=stream_response(NO_USAGE), alert_config=AlertConfig(
        webhook_url="https://hooks.example.test/alert", cost_per_call=None, latency_ms=None,
        error_rate=None, daily_spend=None))
    client.app.state.notifier.post = collect
    client.put("/api/labels/run/capped", json={"budget_usd": 0.02})
    body = dict(BODY, messages=[{"role": "user", "content": "x" * 14000}])
    headers = {"x-agenticledger-run-id": "capped", "x-agenticledger-session-id": "c-1"}
    for _ in range(2):
        assert _post(client, body, **headers).status_code == 200
    client.portal.call(client.app.state.notifier.flush)
    warning, = [p for p in fired if p.get("type") == "run_ceiling_approaching"]
    assert "has spent $0.02 of its $0.02 ceiling, includes estimate $0.02" in warning["message"]
    # The refusal quotes the note with the decimals of the figure beside it.
    assert _post(client, body, **headers).status_code == 200
    message = _post(client, body, **headers).json()["error"]["message"]
    assert "($0.03 of $0.02, includes estimate $0.03)" in message


def test_run_summary_notification_names_the_estimated_part(proxy):
    fired = []

    async def collect(url, payload):
        fired.append(payload)
        return True, None

    done = sse({"choices": [{"index": 0, "delta": {"content": "ALL TASKS COMPLETE"}, "finish_reason": "stop"}]})
    client = proxy(handler=stream_response(done), completion_promise=r"ALL TASKS COMPLETE",
                   budget_daily=50.0, alert_config=AlertConfig(
                       webhook_url="https://hooks.example.test/alert", cost_per_call=None,
                       latency_ms=None, error_rate=None, daily_spend=None))
    client.app.state.notifier.post = collect
    body = dict(BODY, messages=[{"role": "user", "content": "x" * 40000}],
                stream_options={"include_usage": False})
    for i in (1, 2):
        _post(client, body, **{"x-agenticledger-run-id": "night", "x-agenticledger-session-id": f"n-{i}",
                               "x-agenticledger-iteration": str(i)})
    client.portal.call(client.app.state.notifier.flush)
    report = [p for p in fired if p.get("type") == "run_complete"][-1]
    assert "(includes estimate $0." in report["message"]
    assert "unpriced" not in report["message"]


def test_team_spend_today_shows_its_estimated_part(proxy):
    client = proxy(handler=stream_response(NO_USAGE))
    card = client.post("/api/tokens", json={"name": "team-b", "role": "ingest", "budget_daily": 5.0}).json()["token"]
    body = dict(BODY, messages=[{"role": "user", "content": "x" * 40000}])
    _post(client, body, **{"x-agenticledger-ingest-key": card})
    team, = client.get("/api/reports?days=1").json()["teams"]
    assert team["spent_today"] == team["spent_today_estimated_usd"] == pytest.approx(0.025, abs=1e-3)
    assert team["over_budget"] is False


async def test_estimated_cost_counts_only_calls_without_a_cost_in_the_period(store):
    import time

    now = time.time()
    resp = CanonicalResponse(content="ok", tool_calls=None, stop_reason="stop",
                             tokens_in=None, tokens_out=None, latency_ms=1)
    old = CanonicalRequest(messages=[], timestamp=now - 86400 * 2, model_id="gpt-4o", provider="openai")
    new = CanonicalRequest(messages=[], timestamp=now, model_id="gpt-4o", provider="openai")
    await store.save("old", old, resp, session_id="s", status_code=200, budget_estimate_usd=4.0)
    await store.save("new", new, resp, session_id="s", status_code=200, budget_estimate_usd=1.5)
    priced = CanonicalResponse(content="ok", tool_calls=None, stop_reason="stop", tokens_in=1,
                               tokens_out=1, latency_ms=1, cost_usd=2.0)
    # A row with a recorded cost counts at that cost, whatever estimate it carries.
    await store.save("both", new, priced, session_id="s", status_code=200, budget_estimate_usd=9.0)
    assert await store.get_estimated_cost(now - 60) == 1.5
    assert await store.get_estimated_cost(0) == 5.5
    assert await store.get_period_cost(now - 60) == 3.5


def test_each_call_carries_its_estimate_wherever_calls_are_listed(proxy):
    client = proxy(handler=stream_response(NO_USAGE), budget_daily=5.0)
    headers = {"x-agenticledger-session-id": "s-list", "x-agenticledger-run-id": "r-list"}
    with client.websocket_connect("/ws") as ws:
        response = _post(client, BODY, **headers)
        event = ws.receive_json()
    estimate = _explain(client, response)["budget_estimate_usd"]
    assert estimate > 0
    assert event["cost_usd"] is None and event["budget_estimate_usd"] == estimate
    row, = client.get("/api/runs/r-list/calls").json()
    assert row["cost_usd"] is None and row["budget_estimate_usd"] == estimate

    from agenticledger.proxy.mcp import _call_summary
    assert _call_summary(1, {"cost_usd": None, "budget_estimate_usd": estimate})["budget_estimate_usd"] == estimate
    call = {"action_id": "a", "timestamp": "2026-01-01T00:00:00+00:00", "model_id": "gpt-4o",
            "status_code": 200, "session_id": "s", "latency_ms": 1.0, "messages": []}
    steps = build_steps([dict(call, cost_usd=None, budget_estimate_usd=0.25),
                         dict(call, action_id="b", cost_usd=0.5, budget_estimate_usd=0.75)], [], [])["steps"]
    by_id = {s["id"]: s for s in steps if s.get("id") in ("a", "b")} or {i: s for i, s in enumerate(steps)}
    estimates = sorted(str(s.get("budget_estimate_usd")) for s in by_id.values())
    assert estimates == ["0.25", "None"]


def test_cli_and_export_name_the_estimated_part(capsys):
    from agenticledger import cli
    from agenticledger.proxy.export import render_html_report

    status = {"total_cost_usd": 0.5, "estimated_cost_usd": 0.25, "status": "running"}
    assert cli._decide_stop(status, 1, 9, 0.5) == "budget reached ($0.50 of $0.50, includes estimate $0.25)"
    assert cli._decide_stop({"total_cost_usd": 0.5}, 1, 9, 0.5) == "budget reached ($0.50 of $0.50)"
    cli._print_summary("r", 1, status, "x")
    assert "cost:       $0.5000, includes estimate $0.2500" in capsys.readouterr().err
    cli._print_summary("r", 1, {"total_cost_usd": 0.5}, "x")
    assert "includes estimate" not in capsys.readouterr().err

    calls = [{"action_id": "a", "timestamp": "2026-01-01T00:00:00+00:00", "model_id": "gpt-4o",
              "status_code": 200, "cost_usd": None, "budget_estimate_usd": 0.25},
             {"action_id": "b", "timestamp": "2026-01-01T00:00:01+00:00", "model_id": "gpt-4o",
              "status_code": 200, "cost_usd": 0.5, "budget_estimate_usd": 0.75}]
    page = render_html_report(build_export("s", calls))
    assert page.count("$0.250000 (estimate)") == 1 and "$0.750000" in page
    assert "(includes estimate $0.250000)" in page
    assert "(estimate" not in render_html_report(build_export("s", calls[1:]))


def test_a_resumed_run_at_its_budget_says_how_much_is_estimated(tmp_path, monkeypatch, capsys):
    from agenticledger import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.subprocess, "run", Mock())
    monkeypatch.setattr(cli, "httpx", Mock())
    monkeypatch.setattr(cli, "_fetch_status", Mock(return_value={
        "iterations": 3, "total_cost_usd": 1.0, "estimated_cost_usd": 0.4}))
    assert cli.main(["run", "resume", "--budget", "1", "--max-iterations", "4", "--", "agent"]) == 0
    assert "budget reached ($1.00 of $1.00, includes estimate $0.40)" in capsys.readouterr().err


# ── Release check repairs ────────────────────────────────────────────────────

def _mixed_gateway(request):
    """One address, two backends: gpt-4o takes the option, gpt-4o-mini refuses it."""
    body = json.loads(request.content)
    if body["model"] == "gpt-4o-mini" and "stream_options" in body:
        return httpx.Response(400, json={"error": {"message": "Unrecognized request argument supplied: stream_options"}})
    return stream_response(NO_USAGE)


@pytest.mark.parametrize("order", [("gpt-4o", "gpt-4o-mini"), ("gpt-4o-mini", "gpt-4o")])
def test_what_one_model_accepts_is_not_assumed_for_another_on_the_same_address(proxy, order):
    client = proxy(handler=_mixed_gateway)
    for model in order + order:
        assert _post(client, dict(BODY, model=model)).status_code == 200, model
    asked = {m: ["stream_options" in json.loads(r.content) for r in client.upstream.requests
                 if json.loads(r.content)["model"] == m] for m in order}
    # The accepting model is asked every time. The refusing one is asked
    # once, resent once, then left alone.
    assert asked["gpt-4o"] == [True, True]
    assert asked["gpt-4o-mini"] == [True, False, False]


@pytest.mark.parametrize("max_tokens", [-1, -1000000, 0])
@pytest.mark.parametrize("stream", [True, False])
def test_a_max_tokens_that_is_not_positive_never_books_a_negative_estimate(proxy, max_tokens, stream):
    answer = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
    handler = stream_response(NO_USAGE) if stream else httpx.Response(200, json=answer)
    client = proxy(handler=handler, budget_daily=5.0)
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": max_tokens, "stream": stream}
    req = app_module.normalize_request(body, "v1/chat/completions")
    assert estimate_call_cost(req) == estimate_call_cost(
        app_module.normalize_request({k: v for k, v in body.items() if k != "max_tokens"}, "v1/chat/completions"))
    row = _explain(client, _post(client, body))
    assert row["budget_estimate_usd"] is not None and row["budget_estimate_usd"] >= 0

    async def spend():
        return await client.app.state.store.get_period_cost(0)

    assert client.portal.call(spend) >= 0
    assert client.app.state.reservations.empty()


def test_an_estimate_is_never_below_zero_whatever_the_cap():
    req = CanonicalRequest(messages=[], timestamp=0, model_id="gpt-4o", provider="openai")
    resp = CanonicalResponse(content="ok", tool_calls=None, stop_reason=None, tokens_in=None,
                             tokens_out=None, latency_ms=1)
    assert estimate_missing_usage_cost(req, resp, -9.0) == 0.0


def test_text_outside_ascii_is_not_reserved_below_its_real_size():
    """Chinese runs near one token per character. Counted as plain
    characters it was reserved at a quarter of that."""
    from agenticledger.proxy.reservations import estimate_input_tokens

    def tokens(text):
        return estimate_input_tokens(CanonicalRequest(
            messages=[{"role": "user", "content": text}], timestamp=0, model_id="gpt-4o", provider="openai"))

    base = tokens("")
    assert tokens("\u4f60" * 40000) - base >= 40000
    assert tokens("x" * 40000) - base == 10000
    req = CanonicalRequest(messages=[], timestamp=0, model_id="gpt-4o", provider="openai")
    resp = CanonicalResponse(content="\u4f60" * 4000, tool_calls=None, stop_reason=None, tokens_in=None,
                             tokens_out=None, latency_ms=1)
    assert estimate_missing_usage_cost(req, resp, 1.0) >= compute_cost("gpt-4o", 0, 4000)


def test_prose_that_starts_like_a_data_url_is_counted_as_text():
    from agenticledger.proxy.reservations import INLINE_ATTACHMENT_TOKENS, estimate_input_tokens

    def tokens(text):
        return estimate_input_tokens(CanonicalRequest(
            messages=[{"role": "user", "content": text}], timestamp=0, model_id="gpt-4o", provider="openai"))

    assert tokens("data:text/plain;base64," + "word " * 200000) > 200000
    assert tokens("data:image/png;base64," + "A" * 1000000) < 2 * INLINE_ATTACHMENT_TOKENS


def test_filter_survives_a_deeply_nested_line_and_reads_a_long_line_once(monkeypatch):
    relay = UsageChunkFilter()
    nested = b"data: " + b"[" * 200000 + b'"usage"\n\n'
    assert relay.feed(nested) == nested
    # A long line arriving in small pieces: each byte is searched once (plus
    # the one byte kept back for a split CRLF), not once per piece.
    from agenticledger.proxy.providers import openai as openai_module

    searched = []

    class Counting:
        def search(self, data, pos=0):
            searched.append(len(data) - pos)
            return openai_module.re.compile(rb"\r\n|\n|\r").search(data, pos)

    monkeypatch.setattr(openai_module, "_LINE_END", Counting())
    relay = UsageChunkFilter()
    line = b"data: " + b"x" * 60000 + b"\r\n\r\n"
    out = b"".join(relay.feed(line[i:i + 100]) for i in range(0, len(line), 100)) + relay.flush()
    assert out == line
    assert sum(searched) < 2 * len(line) + 2 * len(searched)
    relay = UsageChunkFilter()
    usage = _event(USAGE)
    stream = _event(CONTENT) + usage + b"data: [DONE]\n\n"
    out = b"".join(relay.feed(stream[i:i + 7]) for i in range(0, len(stream), 7)) + relay.flush()
    assert out == _event(CONTENT) + b"data: [DONE]\n\n"
