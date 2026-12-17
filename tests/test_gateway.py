"""The gateway changes only explicitly routed calls. Upstreams and embeddings are simulated."""
import json
from collections import Counter

import httpx2 as httpx
import pytest

from agenticledger.config import _file_values
from agenticledger.proxy.gateway import Gateway
from agenticledger.proxy.gateway_cache import SemanticCache
from agenticledger.proxy.policy import Policy
from agenticledger.proxy.redact import Redactor

from .conftest import anthropic_response, openai_response, openai_sse

CHAT = "/v1/chat/completions"
RULE = dict(provider="openai", model="desk", targets={"gpt-4o-mini": 1}, fallbacks=["gpt-4o"])
CONFIG = {"routes": [RULE]}
CACHE = dict(routes=[dict(RULE, semantic_cache=True)], cache=dict(port=18888, model="local", capacity=2))
HEADERS = {"x-agenticledger-session-id": "desk", "x-agenticledger-user-id": "sam",
           "x-agenticledger-cache": "semantic", "authorization": "Bearer test"}


def _call(client, text="When are you open?", headers=HEADERS, **extra):
    body = dict(model="desk", messages=[{"role": "user", "content": text}], temperature=0)
    return client.post(CHAT, headers=headers, json={**body, **extra})


def _answer(request):
    return httpx.Response(200, json=openai_response("Weekdays", model=json.loads(request.content)["model"]))


def test_toml_routing_and_smooth_weighted_rotation(proxy, tmp_path):
    path = tmp_path / "ledger.toml"
    path.write_text("""
[[gateway.routes]]
model = "desk"
provider = "openai"
targets = { "gpt-4o-mini" = 2, "gpt-4.1-mini" = 1 }
max_bytes = 500
tools = false
[[gateway.routes]]
model = "desk"
provider = "openai"
targets = { "gpt-4o" = 1 }
""")
    client = proxy(handler=_answer, gateway_config=_file_values(path)["AGENTICLEDGER_GATEWAY"])
    models = [_call(client).headers["x-agenticledger-model"] for _ in range(9)]
    assert models == ["gpt-4o-mini", "gpt-4.1-mini", "gpt-4o-mini"] * 3
    assert _call(client, "x" * 512).json()["model"] == "gpt-4o"
    assert _call(client, tools=[{"type": "function"}]).json()["model"] == "gpt-4o"
    raw = b'{"model": "untouched", "messages": []}'
    assert "x-agenticledger-model" not in client.post(CHAT, content=raw).headers
    assert client.upstream.last_request.content == raw
    assert "x-agenticledger-cache" not in client.upstream.requests[0].headers
    pools = client.get("/api/gateway").json()["routes"]
    assert pools[0]["attempts"] == Counter(models) and pools[1]["stats"]["requests"] == 2


@pytest.mark.parametrize("patch", [dict(targets={}), dict(targets={"a": True}), dict(fallbacks=["gpt-4o-mini"]),
                                   dict(max_bytes=-1), dict(semantic_cache=True), dict(tools=0),
                                   dict(provider="bedrock"), dict(url="https://other.test")])
def test_invalid_rules_fail_startup(patch):
    with pytest.raises(ValueError):
        Gateway({"routes": [{**RULE, **patch}]}, allow_cache=True)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", [429, 503, "connect"])
def test_fallback_selects_actual_model_for_capture_and_billing(proxy, stream, failure):
    def respond(request):
        assert request.headers["authorization"] == "Bearer test"
        if json.loads(request.content)["model"] == "gpt-4o-mini":
            if failure == "connect":
                raise httpx.ConnectError("simulated")
            return httpx.Response(failure, json={"error": "busy"})
        if stream:
            return httpx.Response(200, content=openai_sse(), headers={"content-type": "text/event-stream"})
        return _answer(request)

    client = proxy(handler=respond, gateway_config=CONFIG)
    response = _call(client, stream=stream)
    assert response.status_code == 200 and response.headers["x-agenticledger-attempts"] == "2"
    assert response.headers["x-agenticledger-model"] == "gpt-4o"
    assert [json.loads(r.content)["model"] for r in client.upstream.requests] == ["gpt-4o-mini", "gpt-4o"]
    row, = client.get("/session/desk").json()
    assert row["model_id"] == "gpt-4o" and row["cost_usd"] > 0
    assert "agenticledger_gateway_fallbacks_total 1" in client.get("/metrics").text


def test_never_retry_auth_read_errors_or_after_emergency_stop(proxy):
    client = proxy(gateway_config=CONFIG, handler=lambda r: httpx.Response(401))
    assert _call(client).status_code == 401

    def timeout(request):
        raise httpx.ReadTimeout("already sent")

    client.upstream.set(timeout)
    assert _call(client).status_code == 502

    def stop(request):
        client.app.state.stop_generation += 1
        return httpx.Response(429)

    client.upstream.set(stop)
    assert _call(client).status_code == 429
    assert len(client.upstream.requests) == 3


def test_anthropic_route_does_not_rewrite_other_dialects(proxy):
    rule = dict(provider="anthropic", model="desk", targets={"claude-3-5-sonnet": 1})
    client = proxy(gateway_config={"routes": [rule]}, handler=lambda r: httpx.Response(200, json=anthropic_response()))
    body = {"model": "desk", "messages": [], "max_tokens": 30}
    for path in [CHAT, "/v1/messages/count_tokens", "/v1/messages"]:
        client.post(path, json=body)
        assert client.upstream.last_json()["model"] == ("claude-3-5-sonnet" if path == "/v1/messages" else "desk")


@pytest.mark.parametrize("blocked", ["desk", "gpt-4o-mini", "gpt-4o"])
def test_policy_covers_entire_route(proxy, blocked):
    client = proxy(gateway_config=CONFIG, policy=Policy.from_values(deny_models=blocked))
    assert _call(client).status_code == 403
    assert not client.upstream.requests


def test_team_card_and_gateway_admin_controls(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy(gateway_config=CONFIG)
    master = {"x-agenticledger-api-key": "master-key"}
    token = client.post("/api/tokens", headers=master, json={
        "name": "desk", "role": "ingest", "deny_models": ["gpt-4o"]}).json()["token"]
    assert _call(client, headers={"x-agenticledger-ingest-key": token}).status_code == 403
    assert not client.upstream.requests
    assert client.get("/api/gateway").status_code == 401
    assert client.delete("/api/gateway/cache").status_code == 401
    assert client.get("/api/gateway", headers=master).is_success


def test_unpriced_fallback_cannot_evade_budget(proxy):
    client = proxy(gateway_config={"routes": [dict(RULE, fallbacks=["no-price"])]},
                   budget_daily=5, budget_unpriced="refuse")
    result = _call(client)
    assert result.status_code == 429 and "no-price" in result.text
    assert not client.upstream.requests


@pytest.fixture
def embeddings(monkeypatch):
    seen = []

    async def embed(self, text):
        seen.append(text)
        return (0.0, 1.0) if "parking" in text else (1.0, 0.0)

    monkeypatch.setattr(SemanticCache, "embed", embed)
    return seen


def test_semantic_hit_has_fresh_ids_and_zero_charge_and_can_be_purged(proxy, embeddings):
    client = proxy(gateway_config=CACHE, handler=_answer)
    first = _call(client)
    second = _call(client, "What are your opening hours?")
    assert first.headers["x-agenticledger-cache"] == "miss"
    assert second.headers["x-agenticledger-cache"] == "hit"
    assert second.json()["id"] != first.json()["id"] and second.json()["usage"]["total_tokens"] == 0
    assert second.headers["x-agenticledger-attempts"] == "0" and len(client.upstream.requests) == 1
    rows = client.get("/session/desk").json()
    assert len(rows) == 2 and rows[0]["cost_usd"] > 0 and rows[1]["cost_usd"] == 0
    assert rows[1]["content"] == "Weekdays" and rows[1]["model_id"] == "gpt-4o-mini"
    assert _call(client, "Any parking?").headers["x-agenticledger-cache"] == "miss"
    assert client.delete("/api/gateway/cache").is_success
    assert _call(client).headers["x-agenticledger-cache"] == "miss"
    assert client.delete("/api/sessions/desk").is_success
    assert client.get("/api/gateway").json()["entries"] == 0
    assert _call(client).headers["x-agenticledger-cache"] == "miss"
    assert client.post("/api/stop").is_success
    assert _call(client).status_code == 429 and len(embeddings) == 5


def test_semantic_scope_and_guardrails(proxy, embeddings):
    client = proxy(gateway_config=CACHE, handler=_answer)
    for change in ({}, {"authorization": "Bearer other"}, {"x-agenticledger-user-id": "lee"},
                   {"x-agenticledger-session-id": "different"}):
        assert _call(client, headers={**HEADERS, **change}).headers["x-agenticledger-cache"] == "miss"
    for prompt in ("Open at 3?", "Open at 4?", "Not open at 4?"):
        assert _call(client, prompt).headers["x-agenticledger-cache"] == "miss"
    assert client.get("/api/gateway").json()["entries"] == 2
    for change in (dict(headers={}), dict(temperature=1), dict(tools=[]), dict(messages=[]),
                   dict(response_format={"type": "json_object"})):
        assert _call(client, **change).headers["x-agenticledger-cache"] == "bypass"
    assert len(embeddings) == 7 and len(client.upstream.requests) == 12


@pytest.mark.parametrize("settings", [dict(capture_level="metadata"), dict(redactor=Redactor(["email"]))])
def test_private_capture_bypasses_local_embeddings(proxy, embeddings, settings):
    client = proxy(handler=_answer, gateway_config=CACHE, **settings)
    assert _call(client).headers["x-agenticledger-cache"] == "bypass" and not embeddings


def test_bad_embeddings_fall_back_to_model_without_forwarding_secrets(proxy, monkeypatch):
    client = proxy(gateway_config=CACHE, handler=_answer)

    async def respond(self, url, **kwargs):
        assert url == "http://127.0.0.1:18888/v1/embeddings"
        assert kwargs == {"json": {"model": "local", "input": "When are you open?"}}
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": [{"embedding": [0, 0]}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", respond)
    assert _call(client).headers["x-agenticledger-cache"] == "bypass"
    assert client.get("/api/gateway").json()["routes"][0]["stats"]["embedding_errors"] == 1


def test_only_completed_primary_answers_are_reusable(proxy, embeddings):
    client = proxy(gateway_config=CACHE)
    for response in (httpx.Response(200, json=openai_response(finish_reason="length")),
                     httpx.Response(200, json=openai_response(), headers={"cache-control": "no-store"}),
                     httpx.Response(200, json=openai_response(), headers={"set-cookie": "session=private"})):
        client.upstream.set(response)
        assert _call(client).headers["x-agenticledger-cache"] == "miss"
        assert client.get("/api/gateway").json()["entries"] == 0
    client.upstream.set(lambda r: httpx.Response(503) if json.loads(r.content)["model"] == "gpt-4o-mini"
                        else _answer(r))
    assert _call(client).headers["x-agenticledger-attempts"] == "2"
    assert client.get("/api/gateway").json()["entries"] == 0


def test_real_local_embedding_transport_and_expiration(proxy):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, HTTPServer

    requests = []

    class Local(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            requests.append((self.path, self.headers, body))
            self.send_response(200)
            self.end_headers()
            vector = [1, 0.01] if "hours" in body["input"] else [1, 0]
            self.wfile.write(json.dumps({"data": [{"embedding": vector}]}).encode())

    with HTTPServer(("127.0.0.1", 0), Local) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cache = dict(CACHE["cache"], port=server.server_port, ttl_seconds=1)
            client = proxy(gateway_config=dict(CACHE, cache=cache), handler=_answer)
            assert _call(client).headers["x-agenticledger-cache"] == "miss"
            assert _call(client, "What are your hours?").headers["x-agenticledger-cache"] == "hit"
            assert len(client.upstream.requests) == 1
            time.sleep(1.1)
            assert _call(client).headers["x-agenticledger-cache"] == "miss"
            assert len(requests) == 3
            for path, headers, payload in requests:
                assert path == "/v1/embeddings" and set(payload) == {"model", "input"}
                assert not headers.get("Authorization") and not headers.get("x-agenticledger-user-id")
        finally:
            server.shutdown()
            thread.join(3)


def test_review_publish_and_restore_live(proxy):
    client = proxy(handler=_answer, gateway_config=CONFIG)
    draft = {"version": 0, "routes": [dict(RULE, targets={"gpt-4.1-mini": 3, "gpt-4o-mini": 1})]}
    preview = client.post("/api/gateway/preview", json=draft)
    assert preview.json() == {"routes": draft["routes"], "warnings": []}
    assert not client.upstream.requests
    assert client.get("/api/gateway").json()["version"] == 0
    assert client.post("/api/gateway/publish", json=draft).json() == {"version": 1}
    assert client.post("/api/gateway/publish", json=draft).status_code == 409
    actual = [_call(client).json()["model"] for _ in range(4)]
    assert Counter(actual) == draft["routes"][0]["targets"]
    assert client.post("/api/gateway/publish", json={"version": 1, "restore": 0}).is_success
    assert _call(client).json()["model"] == "gpt-4o-mini"
    assert client.get("/api/gateway").json()["startup"]
    restore = {"version": 2, "restore": 1}
    assert client.post("/api/gateway/preview", json=restore).json()["routes"] == draft["routes"]
    assert client.post("/api/gateway/publish", json=restore).is_success
    assert _call(client).json()["model"] == "gpt-4.1-mini"
    assert "agenticledger_gateway_requests_total 6" in client.get("/metrics").text
    history = client.get("/api/gateway/history").json()
    assert [item["restored_from"] for item in history] == [1, 0, None]
    assert [row["target"] for row in client.get("/api/audit?action=gateway_publish").json()] == ["3", "2", "1"]


def test_live_gateway_durable_and_concurrent_writers(proxy, tmp_path):
    dsn = "sqlite:///" + str(tmp_path / "gateway.db")
    a, b = proxy(dsn=dsn), proxy(dsn=dsn)
    assert a.post("/api/gateway/publish", json=dict(CONFIG, version=0)).is_success
    assert b.post("/api/gateway/publish", json=dict(routes=[], version=0)).status_code == 409
    c = proxy(dsn=dsn, handler=_answer)
    assert _call(c).json()["model"] == "gpt-4o-mini"
    assert c.post("/api/gateway/publish", json=dict(restore=0, version=1)).is_success
    d = proxy(dsn=dsn, gateway_config={"routes": [dict(RULE, targets={"new": 1})]})
    assert d.get("/api/gateway").json()["routes"][0]["rule"]["targets"] == {"new": 1}


def test_live_gateway_refuses_unaudited_changes(proxy, monkeypatch):
    client = proxy(gateway_config=CONFIG)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(client.app.state.store, "add_audit", unavailable)
    assert client.post("/api/gateway/publish", json=dict(version=0, routes=[])).status_code == 503
    assert client.get("/api/gateway/history").json() == []
    assert client.get("/api/gateway").json()["routes"][0]["rule"] == RULE


def test_gateway_draft_limits_and_policy(proxy):
    client = proxy(policy=Policy.from_values(deny_models="blocked"))
    for body in (dict(routes=[RULE, RULE]), dict(routes=[dict(RULE, fallbacks=["blocked"])]),
                 dict(routes=[dict(RULE, targets={"blocked": 1})])):
        draft = dict(version=0, **body)
        assert client.post("/api/gateway/preview", json=draft).json()["warnings"]
        assert client.post("/api/gateway/publish", json=draft).status_code == 400
    for body in (dict(routes=None), dict(routes=[dict(RULE, semantic_cache=True)]),
                 dict(restore=False), dict(restore=10), dict(routes=[RULE], url="new"),
                 dict(routes=[dict(RULE, targets={"model": 0})])):
        assert client.post("/api/gateway/publish", json=dict(version=0, **body)).status_code == 400
    assert client.post("/api/gateway/publish", content='{"version":0,"routes":[]}').status_code == 415
    assert client.post("/api/gateway/preview", content='{"version":0,"routes":[],"routes":[]}',
                       headers={"content-type": "application/json"}).status_code == 400
    assert client.get("/api/gateway/history").json() == []


def test_gateway_management_requires_admin(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master")
    client = proxy()
    key = client.post("/api/tokens", json=dict(name="test", role="editor"),
                      headers={"x-agenticledger-api-key": "master"}).json()["token"]
    for url in ("preview", "publish", "history"):
        method = "GET" if url == "history" else "POST"
        path = f"/api/gateway/{url}"
        assert client.request(method, path).status_code == 401
        assert client.request(method, path, headers={"authorization": f"Bearer {key}"}).status_code == 403


def test_publishing_invalidates_cached_replies(proxy, embeddings):
    client = proxy(gateway_config=CACHE, handler=_answer)
    assert _call(client).headers["x-agenticledger-cache"] == "miss"
    assert client.get("/api/gateway").json()["entries"] == 1
    assert client.post("/api/gateway/publish", json={"version": 0, "routes": []}).is_success
    assert client.get("/api/gateway").json()["entries"] == 0


def test_previous_plan_keeps_fallback_and_metrics_on_publish():
    gateway = Gateway(CONFIG, allow_cache=False)
    plan = gateway.plan("v1/chat/completions", {"model": "desk"}, 100)
    plan.pool.stats["requests"] += 1
    gateway.activate([])
    assert plan.models == ["gpt-4o-mini", "gpt-4o"]
    assert not plan.pool.active
    assert not gateway.plan("v1/chat/completions", {"model": "desk"}, 100)
    plan.pool.stats["fallbacks"] += 1
    assert "agenticledger_gateway_fallbacks_total 1" in list(gateway.metrics())
    assert "agenticledger_gateway_requests_total 1" in list(gateway.metrics())


def test_publishing_requires_enabled_audit(proxy):
    client = proxy(gateway_config=CONFIG, audit_enabled=False)
    assert not client.get("/api/gateway").json()["audit_enabled"]
    assert client.post("/api/gateway/publish", json=dict(version=0, routes=[])).status_code == 503
    assert client.get("/api/gateway/history").json() == []
    assert client.get("/api/gateway").json()["version"] == 0
