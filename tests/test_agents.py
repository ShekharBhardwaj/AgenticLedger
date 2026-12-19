"""The execution gateway enforces identity independently from dashboard and proxy credentials."""
import json
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2 as httpx
import pytest

from agenticledger.config import _file_values
from agenticledger.proxy.agent_transport import VERSION
from agenticledger.proxy.agents import AgentGateway
from agenticledger.tls import ensure_cert

ADMIN = {"x-agenticledger-api-key": "master-key"}
CONFIG = {
    "servers": {"shop": {"url": "https://shop.invalid/mcp", "key_env": "AGENTICLEDGER_AGENT_SECRET_SHOP"}},
    "identities": {
        "support": {"tools": ["shop/lookup"], "handoffs": ["billing"]},
        "billing": {"tools": ["shop/refund"], "inbox": {
            "url": "https://billing.invalid/inbox", "key_env": "AGENTICLEDGER_AGENT_SECRET_BILLING"}},
    },
}
BASE = "/api/agents"
MCP = "/agents/mcp/shop"
PEER = "/agents/handoff/billing"


def rpc(method="tools/call", **params):
    return {"jsonrpc": "2.0", "id": "req", "method": method, "params": params}


def grant(client, name="support"):
    result = client.post(f"{BASE}/{name}/credentials", headers=ADMIN, json={"hours": 1})
    assert result.status_code == 201 and result.headers["cache-control"] == "no-store"
    return result.json()


def bearer(card):
    return {"authorization": "Bearer " + card["token"]}


def upstream(request):
    data = json.loads(request.content)
    if request.url.host == "billing.invalid":
        return httpx.Response(202, text="internal status")
    method = data["method"]
    headers = {}
    if method == "initialize":
        headers["mcp-session-id"] = "only-for-this-session"
        result = {"protocolVersion": VERSION, "capabilities": {"tools": {}}}
    elif method == "notifications/initialized":
        return httpx.Response(202)
    elif method == "tools/list":
        schema = {"type": "object"}
        if "cursor" in data["params"]:
            result = {"tools": [{"name": "lookup", "inputSchema": schema}]}
        else:
            result = {"tools": [{"name": "refund", "inputSchema": schema}], "nextCursor": "private-cursor"}
    else:
        assert method == "tools/call"
        result = {"content": [{"type": "text", "text": "order 7332"}]}
    return httpx.Response(200, headers=headers, json={"jsonrpc": "2.0", "id": data["id"], "result": result})


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    monkeypatch.setenv("AGENTICLEDGER_AGENT_SECRET_SHOP", "only-shop")
    monkeypatch.setenv("AGENTICLEDGER_AGENT_SECRET_BILLING", "only-billing")


@pytest.fixture
def gateway(proxy, settings):
    client = proxy(agent_config=CONFIG)
    sent = []

    def record(request):
        if request.method == "DELETE":
            assert request.headers["mcp-session-id"] == "only-for-this-session"
            return httpx.Response(204)
        sent.append(request)
        return upstream(request)

    client.app.state.agents.transport = httpx.MockTransport(record)
    return client, sent


def test_toml_and_validation(settings, tmp_path):
    path = tmp_path / "ledger.toml"
    path.write_text('[agents.servers.shop]\nurl="https://shop.invalid/mcp"\n'
                    '[agents.identities.desk]\ntools=["shop/read"]')
    gateway = AgentGateway(_file_values(path)["AGENTICLEDGER_AGENTS"], True, True)
    assert gateway.permits("desk", "tool", "shop/read")
    for bad in (dict(CONFIG, preview_only=1), dict(CONFIG, extra=[]),
                dict(CONFIG, identities={"bad agent": {}}),
                dict(CONFIG, identities={"a": {"tools": ["shop/*"]}}),
                dict(CONFIG, identities={"a": {"tools": ["missing/get"]}}),
                dict(CONFIG, identities={"a": {"handoffs": ["b"]}, "b": {}}),
                dict(CONFIG, servers={"shop": {"url": "http://shop.invalid"}}),
                dict(CONFIG, servers={"shop": {"url": "https://user:pw@shop.invalid"}}),
                dict(CONFIG, servers={"shop": {"url": "https://shop.invalid?secret=x"}}),
                dict(CONFIG, servers={"shop": {"url": "https://shop.invalid", "key_env": "AGENTICLEDGER_API_KEY"}})):
        with pytest.raises(ValueError):
            AgentGateway(bad, True, True)
    with pytest.raises(ValueError):
        AgentGateway(CONFIG, False, True)
    with pytest.raises(ValueError):
        AgentGateway(CONFIG, True, False)


def test_discovery_and_execution_are_separate_from_read_access(gateway):
    c, sent = gateway
    card = grant(c)
    h = bearer(card)
    assert c.get("/agents/me", headers=h).json()["id"] == "support"
    assert c.get(BASE, headers=h).status_code in (401, 403)
    assert c.post("/mcp", headers=h, json=rpc("tools/list")).status_code in (401, 403)
    assert c.post("/v1/chat/completions", headers=h, json={}).status_code == 403
    assert c.post(MCP, headers=ADMIN, json=rpc("tools/list")).status_code == 401
    assert c.post(MCP, headers=h, json=rpc("initialize")).json()["result"]["protocolVersion"] == VERSION
    assert c.post(MCP, headers=h, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    assert c.post(MCP, headers=h, json=rpc("ping")).json()["result"] == {}
    assert c.get(MCP).status_code == 405
    assert c.post(MCP, headers=h, json=rpc("resources/list")).json()["error"]["code"] == -32601
    assert c.post("/agents/mcp/other", headers=h, json=rpc("tools/list")).status_code == 403
    for name in ("refund", "Lookup", "lookup/../refund", ""):
        assert "error" in c.post(MCP, headers=h, json=rpc(name=name)).json()
    assert not sent and not c.upstream.requests
    listed = c.post(MCP, headers=h, json=rpc("tools/list"))
    assert [t["name"] for t in listed.json()["result"]["tools"]] == ["lookup"]
    assert "private-cursor" not in listed.text and "refund" not in listed.text
    reply = c.post(MCP, headers={**h, "cookie": "auth=secret", "x-agenticledger-agent-name": "billing",
                                 "mcp-session-id": "forged"},
                   json=rpc(name="lookup", arguments={"order": "sensitive-input"}, _meta={"role": "admin"}))
    assert reply.json()["id"] == "req" and "7332" in reply.text
    for request in sent:
        assert request.headers["authorization"] == "Bearer only-shop"
        assert "cookie" not in request.headers and "x-agenticledger-agent-name" not in request.headers
        assert "forged" not in str(request.headers)
    assert sent[-1].headers["mcp-session-id"] == "only-for-this-session"
    assert "mcp-session-id" not in sent[-3].headers
    assert json.loads(sent[-1].content)["params"] == {"name": "lookup", "arguments": {"order": "sensitive-input"}}
    log = c.get("/api/audit", headers=ADMIN)
    assert "agent_tool_denied" in log.text and "agent_delivered" in log.text
    assert any(e["actor"] == "support" and e["target"] == "shop/lookup" for e in log.json())
    for secret in ("sensitive-input", "only-shop", "7332", card["token"]):
        assert secret not in log.text + c.get(BASE, headers=ADMIN).text + c.get("/api/tokens", headers=ADMIN).text
    assert c.get("/api/audit/verify", headers=ADMIN).json()["ok"]


def test_handoff_sender_and_destination_are_server_controlled(gateway):
    c, sent = gateway
    support, billing = bearer(grant(c)), bearer(grant(c, "billing"))
    body = {"message": "review receipt"}
    assert c.post(PEER, headers=billing, json=body).status_code == 403
    assert c.post("/agents/handoff/support", headers=billing, json=body).status_code == 403
    assert c.post(PEER, headers=support, json={**body, "from": "billing"}).status_code == 400
    assert c.post(PEER, headers=support, json={**body, "url": "https://other.invalid"}).status_code == 400
    assert not sent
    reply = c.post(PEER, headers={**support, "x-agenticledger-agent-name": "other"}, json=body)
    assert reply.status_code == 202 and "internal status" not in reply.text
    request, = sent
    assert str(request.url) == "https://billing.invalid/inbox"
    assert request.headers["authorization"] == "Bearer only-billing"
    assert json.loads(request.content) == {"id": reply.json()["id"], "from": "support", "to": "billing", **body}
    assert "review receipt" not in c.get("/api/audit", headers=ADMIN).text


def test_revocation_expiry_and_bad_inputs(gateway, monkeypatch):
    c, sent = gateway
    card = grant(c)
    h = bearer(card)
    assert c.post(BASE + "/support/credentials", headers=ADMIN, json={"hours": -1}).status_code == 400
    assert c.post(MCP, headers={**h, "origin": "https://evil.invalid"}, json=rpc()).status_code == 403
    assert c.post(MCP + "?agent=billing", headers=h, json=rpc()).status_code == 403
    assert c.post(MCP, headers=h, json=[rpc()]).status_code == 400
    assert c.post(MCP, headers=h, content=b"x" * 270000).status_code == 413
    assert c.post(MCP, headers=h, json=rpc(name="lookup", arguments=[])).json()["error"]["code"] == -32602
    assert c.delete("/api/tokens/" + card["token_id"], headers=ADMIN).is_success
    assert c.post(MCP, headers=h, json=rpc(name="lookup")).status_code == 403
    next_card = grant(c)
    monkeypatch.setattr(time, "time", lambda: next_card["expires_at"] + 1)
    assert c.post(PEER, headers=bearer(next_card), json={"message": "stop"}).status_code == 403
    assert not sent


def test_operator_stop_and_stop_during_initialization(gateway):
    c, sent = gateway
    h = bearer(grant(c))
    assert c.post("/api/stop", headers=ADMIN).is_success
    assert c.post(MCP, headers=h, json=rpc(name="lookup")).status_code == 403
    assert c.post(PEER, headers=h, json={"message": "stop"}).status_code == 403
    assert not sent
    assert c.delete("/api/stop", headers=ADMIN).is_success

    def interrupt(request):
        sent.append(request)
        c.app.state.stop_generation += 1
        return upstream(request)

    c.app.state.agents.transport = httpx.MockTransport(interrupt)
    assert c.post(MCP, headers=h, json=rpc(name="lookup")).status_code == 403
    assert len(sent) == 1


def test_revoked_during_initialization(gateway):
    c, sent = gateway
    card = grant(c)

    async def revoke(request):
        sent.append(request)
        await c.app.state.store.revoke_token(card["token_id"], time.time())
        return upstream(request)

    c.app.state.agents.transport = httpx.MockTransport(revoke)
    assert c.post(MCP, headers=bearer(card), json=rpc(name="lookup")).status_code == 403
    assert len(sent) == 1


def test_unavailable_audit_prevents_execution(gateway, monkeypatch):
    c, sent = gateway
    h = bearer(grant(c))

    async def fail(*args):
        raise RuntimeError

    monkeypatch.setattr(c.app.state.store, "add_audit", fail)
    assert c.post(MCP, headers=h, json=rpc(name="lookup")).status_code == 503
    assert c.post(PEER, headers=h, json={"message": "stop"}).status_code == 503
    assert not sent


@pytest.mark.parametrize("code", [302, 401, 503, 200])
def test_upstream_failures_never_retried_or_reflected(gateway, code):
    c, sent = gateway

    def fail(request):
        sent.append(request)
        return httpx.Response(code, text="secret", headers={"Location": "https://other.invalid"})

    c.app.state.agents.transport = httpx.MockTransport(fail)
    reply = c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup"))
    assert reply.status_code == 502 and "secret" not in reply.text
    assert len(sent) == 1


def test_preview_uses_same_policy_and_never_dispatches(proxy, settings):
    c = proxy(agent_config=dict(CONFIG, preview_only=True))
    for kind, target, expected in (("tool", "shop/refund", False), ("tool", "shop/lookup", True),
                                   ("handoff", "billing", True)):
        result = c.post(BASE + "/support/preview", headers=ADMIN, json=dict(kind=kind, target=target))
        assert result.json()["allowed"] is expected
    assert not c.get(BASE, headers=ADMIN).json()["enabled"]
    assert c.post(BASE + "/support/credentials", headers=ADMIN, json={}).status_code == 404
    assert c.post(MCP, json=rpc()).status_code == 404
    assert not c.upstream.requests


def test_real_https_gateway_and_handoff_with_streamed_result(proxy, settings, tmp_path):
    cert, key = ensure_cert(tmp_path, None)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-length"])))
            calls.append((self.path, self.headers["Authorization"], body))
            if self.path == "/inbox" or body["method"] == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            result = ({"protocolVersion": VERSION} if body["method"] == "initialize"
                      else {"content": [{"type": "text", "text": "Delivery on Friday"}]})
            event = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            self.wfile.write(b':connected\r\ndata: {"method":"notifications/progress"}\r\n\r\n')
            self.wfile.write(f"event: message\r\ndata: {event}\r\n\r\n".encode())

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    trust = ssl.create_default_context(cafile=str(cert))
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"https://127.0.0.1:{server.server_port}"
            config = json.loads(json.dumps(CONFIG))
            config["servers"]["shop"]["url"] = url + "/mcp"
            config["identities"]["billing"]["inbox"]["url"] = url + "/inbox"
            c = proxy(agent_config=config)
            h = bearer(grant(c))
            c.app.state.agents.transport = httpx.AsyncHTTPTransport(verify=trust)
            result = c.post(MCP, headers=h, json=rpc(name="lookup"))
            assert result.json()["result"]["content"][0]["text"] == "Delivery on Friday"
            c.app.state.agents.transport = httpx.AsyncHTTPTransport(verify=trust)
            assert c.post(PEER, headers=h, json={"message": "review"}).status_code == 202
            assert len(calls) == 4
            assert calls[2][:2] == ("/mcp", "Bearer only-shop")
            assert calls[3][:2] == ("/inbox", "Bearer only-billing")
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_mcp_resource_and_prompt_grants(proxy, settings):
    config = json.loads(json.dumps(CONFIG))
    uri = "order://terms"
    config["identities"]["support"].update(resources=["shop/" + uri], prompts=["shop/receipt"])
    c = proxy(agent_config=config)
    h = bearer(grant(c))
    calls = []

    def handle(request):
        if request.method == "DELETE":
            return httpx.Response(204)
        data = json.loads(request.content)
        method = data["method"]
        if method in ("initialize", "notifications/initialized"):
            return upstream(request)
        calls.append(data["params"])
        results = {"resources/list": {"resources": [{"name": "terms", "uri": uri},
                                                    {"name": "secret", "uri": "order://secret"}]},
                   "resources/read": {"contents": [{"uri": uri, "text": "terms"}]},
                   "prompts/list": {"prompts": [{"name": "receipt"}, {"name": "secret"}]},
                   "prompts/get": {"messages": [{"role": "user", "content": {"type": "text", "text": "receipt"}}]}}
        return httpx.Response(200, json=dict(jsonrpc="2.0", id=data["id"], result=results[method]))

    c.app.state.agents.transport = httpx.MockTransport(handle)

    def send(method, **params):
        return c.post(MCP, headers=h, json=rpc(method, **params)).json()

    assert set(send("initialize")["result"]["capabilities"]) == {"tools", "resources", "prompts"}
    assert send("resources/read", uri="order://secret")["error"]["code"] == -32003
    assert send("prompts/get", name="secret")["error"]["code"] == -32003
    assert send("prompts/get", name="receipt", arguments={"id": 1})["error"]["code"] == -32602
    assert not calls
    assert send("resources/list")["result"]["resources"] == [{"name": "terms", "uri": uri}]
    assert send("prompts/list")["result"]["prompts"] == [{"name": "receipt"}]
    assert send("resources/read", uri=uri)["result"]["contents"][0]["text"] == "terms"
    assert send("prompts/get", name="receipt", arguments={"id": "1"})["result"]["messages"]
    assert calls[-2:] == [{"uri": uri}, {"name": "receipt", "arguments": {"id": "1"}}]
    uri = "order://other"
    assert c.post(MCP, headers=h, json=rpc("resources/read", uri="order://terms")).status_code == 502
    assert "order://" not in c.get("/api/audit", headers=ADMIN).text


def test_queued_delivery_leases_and_dedup(proxy, settings, monkeypatch):
    from cryptography.fernet import Fernet

    from agenticledger.proxy import inbox

    config = json.loads(json.dumps(CONFIG))
    config["identities"]["billing"]["inbox"] = {"mode": "queue"}
    monkeypatch.delenv("AGENTICLEDGER_HANDOFF_KEY", raising=False)
    with pytest.raises(ValueError):
        AgentGateway(config, True, True)
    monkeypatch.setenv("AGENTICLEDGER_HANDOFF_KEY", Fernet.generate_key().decode())
    c = proxy(agent_config=config)
    support, billing = bearer(grant(c)), bearer(grant(c, "billing"))
    body = {"message": "private receipt"}
    assert c.post(PEER, headers=support, json=body).status_code == 400
    support["Idempotency-Key"] = "order-7332"
    first = c.post(PEER, headers=support, json=body)
    assert first.status_code == 202 and first.json()["queued"]
    assert c.post(PEER, headers=support, json=body).json() == first.json()
    assert c.post(PEER, headers=support, json={"message": "wrong"}).status_code == 409
    db = c.app.state.store
    rows = c.portal.call(db._dataset_read, "SELECT * FROM agent_inbox", [])
    assert len(rows) == 1 and "private receipt" not in str(rows)
    claim = "/agents/inbox/claim"
    assert c.post(claim, headers=support).status_code == 403
    policy = c.app.state.agents.handoffs["support"]
    policy.remove("billing")
    assert c.post(claim, headers=billing).json()["delivery"] is None
    policy.add("billing")
    delivery = c.post(claim, headers=billing).json()["delivery"]
    assert delivery["message"] == body["message"] and delivery["id"] == first.json()["id"]
    assert c.post(claim, headers=billing).json()["delivery"] is None
    ack = "/agents/inbox/" + delivery["id"] + "/ack"
    now = time.time()
    monkeypatch.setattr(inbox, "time", type("Clock", (), {"time": lambda: now + 61}))
    retry = c.post(claim, headers=billing).json()["delivery"]
    assert retry["id"] == delivery["id"] and retry["lease"] != delivery["lease"]
    assert c.post(ack, headers=billing, json={"lease": delivery["lease"]}).status_code == 409
    assert c.post(ack, headers=billing, json={"lease": retry["lease"]}).is_success
    assert c.post(PEER, headers=support, json=body).json() == first.json()
    assert c.post(claim, headers=billing).json()["delivery"] is None
    assert c.portal.call(db._dataset_read, "SELECT ciphertext FROM agent_inbox", []) == [{"ciphertext": None}]
    assert "private receipt" not in c.get("/api/audit", headers=ADMIN).text


def test_queue_rechecks_stop_and_identity_after_audit(proxy, settings, monkeypatch, tmp_path):
    from cryptography.fernet import Fernet

    key = tmp_path / "queue.key"
    key.write_bytes(Fernet.generate_key())
    monkeypatch.delenv("AGENTICLEDGER_HANDOFF_KEY", raising=False)
    monkeypatch.setenv("AGENTICLEDGER_HANDOFF_KEY_FILE", str(key))
    config = json.loads(json.dumps(CONFIG))
    config["identities"]["billing"]["inbox"] = {"mode": "queue"}
    c = proxy(agent_config=config)
    sender, receiver = grant(c), grant(c, "billing")
    headers = {**bearer(sender), "Idempotency-Key": "test"}
    store = c.app.state.store
    audit = store.add_audit

    async def interrupt(entry):
        result = await audit(entry)
        if entry["action"] == "agent_enqueue":
            c.app.state.stop_generation += 1
        elif entry["action"] == "agent_claim":
            await store.revoke_token(receiver["token_id"], time.time())
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "add_audit", interrupt)
        assert c.post(PEER, headers=headers, json={"message": "before stop"}).status_code == 403
    assert c.post(PEER, headers=headers, json={"message": "after stop"}).status_code == 202
    with monkeypatch.context() as patch:
        patch.setattr(store, "add_audit", interrupt)
        assert c.post("/agents/inbox/claim", headers=bearer(receiver)).status_code == 403
    retry = c.post("/agents/inbox/claim", headers=bearer(grant(c, "billing")))
    assert retry.json()["delivery"]["message"] == "after stop"


def test_a2a_discovery_and_delivery_tasks(proxy, settings, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("AGENTICLEDGER_HANDOFF_KEY", Fernet.generate_key().decode())
    config = dict(a2a_url="https://gateway.invalid", identities={
        "support": {"handoffs": ["billing"]}, "other": {"handoffs": ["billing"]},
        "billing": {"inbox": {"mode": "queue"}}})
    c = proxy(agent_config=config)
    path = "/agents/a2a/billing"
    card = path + "/.well-known/agent-card.json"
    support, billing, other = (
        bearer(grant(c)), bearer(grant(c, "billing")), bearer(grant(c, "other")))
    assert c.get(card, headers=billing).status_code == 403
    assert c.get(card, headers=support).json()["url"] == "https://gateway.invalid" + path

    def call(method, headers=support, **params):
        return c.post(path, headers=headers, json=rpc(method, **params)).json()

    msg = dict(messageId="order-1", role="user", kind="message", parts=[dict(kind="text", text="private")])
    result = call("message/send", message=msg)["result"]
    assert result["status"]["state"] == "submitted"
    ref = result["id"]
    assert call("message/send", message=msg)["result"]["id"] == ref
    assert call("tasks/get", other, id=ref)["error"]["code"] == -32001
    assert call("tasks/cancel", id=ref)["result"]["status"]["state"] == "canceled"
    assert call("tasks/get", id=ref)["result"]["status"]["state"] == "canceled"
    assert c.post("/agents/inbox/claim", headers=billing).json()["delivery"] is None
    ref = call("message/send", message=dict(msg, messageId="order-2"))["result"]["id"]
    delivery = c.post("/agents/inbox/claim", headers=billing).json()["delivery"]
    assert delivery["id"] == ref
    assert call("tasks/get", id=ref)["result"]["status"]["state"] == "working"
    assert call("tasks/cancel", id=ref)["error"]["code"] == -32002
    assert c.post("/agents/inbox/" + ref + "/ack", headers=billing, json={"lease": delivery["lease"]}).is_success
    assert call("tasks/get", id=ref)["result"]["status"]["state"] == "completed"
    assert "private" not in c.get("/api/audit", headers=ADMIN).text


def test_outbound_a2a(proxy, settings):
    config = json.loads(json.dumps(CONFIG))
    config["identities"]["billing"]["inbox"]["mode"] = "a2a"
    client = proxy(agent_config=config)
    sent = []

    def receive(request):
        request_body = json.loads(request.content)
        sent.append(request_body)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": request_body["id"],
                                        "result": {"kind": "task", "status": {"state": "submitted"}}})

    client.app.state.agents.transport = httpx.MockTransport(receive)
    assert client.post(PEER, headers=bearer(grant(client)), json={"message": "refund"}).is_success
    assert sent[0]["method"] == "message/send"
    assert sent[0]["params"]["message"]["parts"] == [{"kind": "text", "text": "refund"}]


def test_mcp_completion_is_limited_to_granted_resource_ids(proxy, settings):
    client = proxy(agent_config=dict(servers=CONFIG["servers"], identities={
        "support": dict(resources=["shop/order://4821", "shop/order://5183"], templates=["shop/order://{id}"])}))
    auth = bearer(grant(client))

    def invoke(method, **params):
        return client.post(MCP, headers=auth, json=rpc(method, **params)).json()

    assert "completions" in invoke("initialize")["result"]["capabilities"]
    template = invoke("resources/templates/list")["result"]["resourceTemplates"][0]
    result = invoke("completion/complete", ref={"type": "ref/resource", "uri": template["uriTemplate"]},
                    argument={"name": "id", "value": "48"})
    assert result["result"]["completion"]["values"] == ["4821"]
    assert invoke("resources/read", uri="order://4822")["error"]["code"] == -32003
