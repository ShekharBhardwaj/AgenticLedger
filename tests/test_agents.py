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
    # The whole answer, not its bare digits: an ID made at random can hold any four digits.
    for secret in ("sensitive-input", "only-shop", "order 7332", card["token"]):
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


LOCAL = {
    "servers": {"shop": {"url": "http://shop:8931/mcp", "local": True,
                         "key_env": "AGENTICLEDGER_AGENT_SECRET_SHOP"}},
    "identities": {
        "support": {"tools": ["shop/lookup"], "handoffs": ["billing"]},
        "billing": {"tools": ["shop/refund"], "inbox": {
            "url": "http://billing:9000/inbox", "local": True, "key_env": "AGENTICLEDGER_AGENT_SECRET_BILLING"}},
    },
}


def test_plain_http_is_only_for_local_destinations(settings):
    def server(**entry):
        return dict(CONFIG, servers={"shop": entry})

    for url in ("http://shop:8931/mcp", "http://localhost:8931/mcp", "http://127.0.0.1/mcp", "http://[::1]:9/mcp",
                "http://10.4.0.7/mcp", "http://172.18.0.5:8931/mcp", "http://192.168.1.20/mcp",
                "https://shop/mcp", "http://browser.tools.svc.cluster.local:8931/mcp",
                "http://shop.internal/mcp"):
        assert AgentGateway(server(url=url, local=True), True, True).servers["shop"].local
    for bad in (server(url="http://shop:8931/mcp"),                      # http needs the flag
                server(url="http://shop:8931/mcp", local=False),
                server(url="http://shop:8931/mcp", local="yes"),
                server(url="http://shop.example.org/mcp", local=False),
                server(url="http://93.184.216.34/mcp", local=True),      # a public address
                server(url="http://169.254.169.254/mcp", local=True),    # link-local, where cloud metadata lives
                server(url="http://[fe80::1]/mcp", local=True),
                server(url="http://0.0.0.0/mcp", local=True),
                server(url="http://-shop/mcp", local=True),
                server(url="http://shop..internal/mcp", local=True),
                server(url="http://shop_tools/mcp", local=True),
                server(url="ftp://shop/mcp", local=True)):
        with pytest.raises(ValueError):
            AgentGateway(bad, True, True)
    with pytest.raises(ValueError, match="local = true"):
        AgentGateway(server(url="http://shop:8931/mcp"), True, True)


def test_timeout_setting_is_bounded(settings):
    def server(value):
        return dict(CONFIG, servers={"shop": {"url": "https://shop.invalid/mcp", "timeout_seconds": value}})

    assert AgentGateway(CONFIG, True, True).servers["shop"].timeout == 30
    for good in (1, 120, 600, 2.5):
        assert AgentGateway(server(good), True, True).servers["shop"].timeout == good
    for bad in (0, 601, -1, "30", True, None, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            AgentGateway(server(bad), True, True)


def local_gateway(proxy, answers):
    """A gateway with local destinations, a recorded transport and a name lookup under test control."""
    client = proxy(agent_config=LOCAL)
    sent, asked = [], []

    def record(request):
        if request.method == "DELETE":
            return httpx.Response(204)
        sent.append(request)
        if request.url.path == "/inbox":
            return httpx.Response(202)
        return upstream(request)

    async def lookup(host, port):
        asked.append((host, port))
        found = answers[host]
        if isinstance(found, Exception):
            raise found
        return found

    client.app.state.agents.transport = httpx.MockTransport(record)
    client.app.state.agents.resolve = lookup
    return client, sent, asked


def test_local_call_goes_only_to_addresses_that_were_checked(proxy, settings):
    c, sent, asked = local_gateway(proxy, {"shop": ["fd00::5", "172.18.0.5", "fd00::5"], "billing": ["10.0.0.9"]})
    h = bearer(grant(c))
    reply = c.post(MCP, headers=h, json=rpc(name="lookup"))
    assert "7332" in reply.text
    assert ("shop", 8931) in asked
    for request in sent:
        # The first checked address is used, the name travels as the Host header, and the key is the server's own.
        assert str(request.url) == "http://[fd00::5]:8931/mcp"
        assert request.headers["host"] == "shop:8931"
        assert request.extensions["sni_hostname"] == "shop"
        assert request.headers["authorization"] == "Bearer only-shop"
    assert c.post(PEER, headers=h, json={"message": "review"}).status_code == 202
    assert str(sent[-1].url) == "http://10.0.0.9:9000/inbox" and sent[-1].headers["host"] == "billing:9000"
    assert sent[-1].headers["authorization"] == "Bearer only-billing"
    assert "agent_delivered" in c.get("/api/audit", headers=ADMIN).text


def test_an_unreachable_address_falls_back_to_the_next_checked_one(proxy, settings):
    c = proxy(agent_config=LOCAL)
    tried, served = [], []

    async def lookup(host, port):
        return ["10.0.0.1", "10.0.0.2", "10.0.0.3"]

    def record(request):
        tried.append(request.url.host)
        if request.url.host == "10.0.0.1":
            raise httpx.ConnectError("refused")
        if request.method != "DELETE":
            served.append(request)
        return httpx.Response(204) if request.method == "DELETE" else upstream(request)

    c.app.state.agents.transport = httpx.MockTransport(record)
    c.app.state.agents.resolve = lookup
    assert "7332" in c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup")).text
    # Each request tries the dead address, then the next. The third is never needed.
    assert set(tried) == {"10.0.0.1", "10.0.0.2"}
    assert [json.loads(r.content).get("method") for r in served] == [
        "initialize", "notifications/initialized", "tools/call"]

    def dead(request):
        tried.append(request.url.host)
        raise httpx.ConnectError("refused")

    tried.clear()
    c.app.state.agents.transport = httpx.MockTransport(dead)
    assert c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup")).status_code == 502
    assert tried == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


def test_local_https_connects_to_the_checked_address_under_its_own_name(proxy, settings):
    config = json.loads(json.dumps(LOCAL))
    config["servers"]["shop"]["url"] = "https://shop.tools.internal/mcp"
    c = proxy(agent_config=config)
    sent = []

    async def lookup(host, port):
        assert (host, port) == ("shop.tools.internal", 443)
        return ["10.0.0.7"]

    def record(request):
        sent.append(request)
        return httpx.Response(204) if request.method == "DELETE" else upstream(request)

    c.app.state.agents.transport = httpx.MockTransport(record)
    c.app.state.agents.resolve = lookup
    assert "7332" in c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup")).text
    # The certificate is still checked against the name, never against the address.
    assert str(sent[0].url) == "https://10.0.0.7/mcp"
    assert sent[0].headers["host"] == "shop.tools.internal"
    assert sent[0].extensions["sni_hostname"] == "shop.tools.internal"


def test_operator_can_add_the_ranges_their_network_uses(proxy, settings):
    def networks(*values):
        return dict(LOCAL, local_networks=list(values))

    for bad in (networks("100.64.0.0/10", 5), networks("not-a-range"), networks("100.64.0.1/10"),
                networks("0.0.0.0/0"), networks("100.0.0.0/7"), networks("::/0"), networks("2001:db8::/15"),
                networks("169.254.0.0/16"), networks("169.254.169.0/24"), networks("fe80::/64"),
                dict(LOCAL, local_networks="100.64.0.0/10"), networks(*["10.0.0.0/8"] * 33)):
        with pytest.raises(ValueError):
            AgentGateway(bad, True, True)
    # An address outside the defaults is refused until its range is listed.
    literal = json.loads(json.dumps(LOCAL))
    literal["servers"]["shop"]["url"] = "http://100.64.3.4:8931/mcp"
    with pytest.raises(ValueError, match="local_networks"):
        AgentGateway(literal, True, True)
    assert AgentGateway(dict(literal, local_networks=["100.64.0.0/10"]), True, True).servers["shop"].local

    answers = {"shop": ["100.64.3.4"], "billing": ["10.0.0.9"]}
    for allowed, status in (([], 502), (["100.64.0.0/10", "2001:db8:5::/48"], 200)):
        c = proxy(agent_config=networks(*allowed))
        sent = []

        async def lookup(host, port):
            return answers[host]

        def record(request, sent=sent):
            sent.append(request)
            return httpx.Response(204) if request.method == "DELETE" else upstream(request)

        c.app.state.agents.transport = httpx.MockTransport(record)
        c.app.state.agents.resolve = lookup
        assert c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup")).status_code == status
        assert bool(sent) is (status == 200)


@pytest.mark.parametrize("found", [["93.184.216.34"], ["172.18.0.5", "93.184.216.34"], ["169.254.169.254"],
                                   ["::ffff:93.184.216.34"], []])
def test_local_name_pointing_elsewhere_sends_nothing(proxy, settings, found):
    c, sent, asked = local_gateway(proxy, {"shop": found, "billing": found})
    h = bearer(grant(c))
    reply = c.post(MCP, headers=h, json=rpc(name="lookup"))
    assert reply.status_code == 502 and "Nothing was sent" in reply.text
    assert c.post(PEER, headers=h, json={"message": "review"}).status_code == 502
    assert asked and not sent
    log = c.get("/api/audit", headers=ADMIN)
    assert "agent_destination_refused" in log.text and "agent_delivered" not in log.text
    assert "93.184" not in log.text and "169.254" not in log.text
    assert c.get("/api/audit/verify", headers=ADMIN).json()["ok"]


def test_cluster_service_name_is_judged_by_where_it_points(proxy, settings):
    name = "shop.tools.svc.cluster.local"
    config = json.loads(json.dumps(LOCAL))
    config["servers"]["shop"]["url"] = f"http://{name}:8931/mcp"
    answers = {name: ["10.96.14.2"]}
    c = proxy(agent_config=config)
    sent = []

    async def lookup(host, port):
        return answers[host]

    def record(request):
        sent.append(request)
        return httpx.Response(204) if request.method == "DELETE" else upstream(request)

    c.app.state.agents.transport = httpx.MockTransport(record)
    c.app.state.agents.resolve = lookup
    h = bearer(grant(c))
    assert "7332" in c.post(MCP, headers=h, json=rpc(name="lookup")).text
    assert str(sent[0].url) == "http://10.96.14.2:8931/mcp" and sent[0].headers["host"] == name + ":8931"
    # The same name, now answering with a public address: nothing more is sent.
    answers[name] = ["93.184.216.34"]
    before = len(sent)
    assert c.post(MCP, headers=h, json=rpc(name="lookup")).status_code == 502
    assert len(sent) == before


def test_local_name_that_cannot_be_looked_up_fails_closed(proxy, settings):
    c, sent, _ = local_gateway(proxy, {"shop": OSError("no such host")})
    reply = c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup"))
    assert reply.status_code == 502 and "no such host" not in reply.text and not sent
    assert "agent_delivery_failed" in c.get("/api/audit", headers=ADMIN).text


def test_local_literal_and_https_destinations_are_not_rewritten(proxy, settings):
    config = json.loads(json.dumps(LOCAL))
    config["servers"]["shop"]["url"] = "http://127.0.0.1:8931/mcp"
    c = proxy(agent_config=config)
    sent = []

    async def never(host, port):
        raise AssertionError("an address needs no lookup")

    def record(request):
        sent.append(request)
        return httpx.Response(204) if request.method == "DELETE" else upstream(request)

    c.app.state.agents.transport = httpx.MockTransport(record)
    c.app.state.agents.resolve = never
    assert "7332" in c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup")).text
    assert str(sent[0].url) == "http://127.0.0.1:8931/mcp"
    # A remote https destination never consults the lookup at all.
    c2 = proxy(agent_config=CONFIG)
    c2.app.state.agents.transport = httpx.MockTransport(record)
    c2.app.state.agents.resolve = never
    assert "7332" in c2.post(MCP, headers=bearer(grant(c2)), json=rpc(name="lookup")).text
    assert str(sent[-1].url).startswith("https://shop.invalid/mcp")


def test_registry_describes_servers_without_addresses_or_keys(proxy, settings):
    config = json.loads(json.dumps(LOCAL))
    config["servers"]["web"] = {"url": "https://web.invalid/mcp", "timeout_seconds": 120}
    listed = c_text = proxy(agent_config=config).get(BASE, headers=ADMIN)
    assert listed.json()["servers"] == [
        {"id": "shop", "transport": "http", "local": True, "encrypted": False, "timeout_seconds": 30, "sessions": False,
         "session_minutes": None},
        {"id": "web", "transport": "http", "local": False, "encrypted": True, "timeout_seconds": 120, "sessions": False,
         "session_minutes": None}]
    for secret in ("8931", "web.invalid", "only-shop"):
        assert secret not in c_text.text


def test_real_plain_http_tool_server_on_this_machine(proxy, settings):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_DELETE(self):
            self.send_response(204)
            self.end_headers()

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-length"])))
            calls.append((self.path, self.headers["Host"], self.headers["Authorization"], body.get("method")))
            if body.get("method") == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            result = ({"protocolVersion": VERSION} if body["method"] == "initialize"
                      else {"content": [{"type": "text", "text": "Draft saved"}]})
            data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = json.loads(json.dumps(LOCAL))
            # The real name lookup runs here: localhost resolves on this machine.
            config["servers"]["shop"]["url"] = f"http://localhost:{server.server_port}/mcp"
            c = proxy(agent_config=config)
            reply = c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup"))
            assert reply.json()["result"]["content"][0]["text"] == "Draft saved"
            assert [call[3] for call in calls] == ["initialize", "notifications/initialized", "tools/call"]
            assert all(call[1] == f"localhost:{server.server_port}" and call[2] == "Bearer only-shop"
                       for call in calls)
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_time_limit_is_per_server(proxy, settings):
    import asyncio

    config = json.loads(json.dumps(CONFIG))
    config["servers"]["shop"]["timeout_seconds"] = 1
    c = proxy(agent_config=config)
    sent = []

    async def slow(request):
        sent.append(request)
        await asyncio.sleep(5)
        return upstream(request)

    c.app.state.agents.transport = httpx.MockTransport(slow)
    began = time.monotonic()
    reply = c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup"))
    assert reply.status_code == 502 and time.monotonic() - began < 4
    assert len(sent) == 1
    assert "agent_delivery_failed" in c.get("/api/audit", headers=ADMIN).text


def _answer(request, result=None, **change):
    data = json.loads(request.content)
    if data["method"] == "notifications/initialized":
        return httpx.Response(202)
    body = {"jsonrpc": "2.0", "id": data["id"],
            "result": result or {"protocolVersion": VERSION, "capabilities": {}}}
    body.update(change)
    return httpx.Response(200, json=body)


def _on(method, reply):
    """A tool server that behaves, except for its answer to one kind of request."""
    def serve(request):
        if request.method == "DELETE":
            return httpx.Response(204)
        if json.loads(request.content)["method"] == method:
            return reply(request)
        return _answer(request, {"content": [{"type": "text", "text": "order 7332"}]}
                       if json.loads(request.content)["method"] == "tools/call" else None)
    return serve


BAD_REPLIES = {
    "larger than the gateway reads": _on("tools/call", lambda r: httpx.Response(
        200, headers={"content-type": "application/json"}, content=b'{"pad": "' + b"x" * (2 * 1024 * 1024) + b'"}')),
    "an answer to another request": _on("tools/call", lambda r: _answer(r, {"content": []}, id=999)),
    "an answer with a text ID": _on("tools/call", lambda r: _answer(r, {"content": []}, id="1")),
    "a protocol error": _on("tools/call", lambda r: _answer(r, error={"code": -32000, "message": "no"})),
    "not JSON-RPC 2.0": _on("tools/call", lambda r: _answer(r, {"content": []}, jsonrpc="1.0")),
    "a result that is not an object": _on("tools/call", lambda r: httpx.Response(
        200, json={"jsonrpc": "2.0", "id": json.loads(r.content)["id"], "result": ["x"]})),
    "content that is not a list": _on("tools/call", lambda r: _answer(r, {"content": "order 7332"})),
    "an error flag that is not true or false": _on("tools/call", lambda r: _answer(r, {"content": [], "isError": "no"})),
    "a web page": _on("tools/call", lambda r: httpx.Response(200, headers={"content-type": "text/html"}, text="<p>hi</p>")),
    "a redirect": _on("tools/call", lambda r: httpx.Response(307, headers={"location": "https://elsewhere.invalid/mcp"})),
    "a session ID with a space in it": _on("initialize", lambda r: httpx.Response(
        200, headers={"mcp-session-id": "two words"},
        json={"jsonrpc": "2.0", "id": json.loads(r.content)["id"],
              "result": {"protocolVersion": VERSION, "capabilities": {}}})),
    "another protocol version": _on("initialize", lambda r: _answer(r, {"protocolVersion": "1999-01-01", "capabilities": {}})),
}


@pytest.mark.parametrize("why", BAD_REPLIES)
def test_an_answer_the_gateway_cannot_trust_is_never_passed_on(gateway, why):
    c, _ = gateway
    seen = []

    def serve(request):
        seen.append(request)
        return BAD_REPLIES[why](request)

    c.app.state.agents.transport = httpx.MockTransport(serve)
    reply = c.post(MCP, headers=bearer(grant(c)), json=rpc(name="lookup", arguments={"order": "7332"}))
    assert reply.status_code == 502, why
    assert reply.json()["detail"] == "No confirmed result. Check delivery before retrying."
    assert "order 7332" not in reply.text and "xxxx" not in reply.text
    # Nothing was followed elsewhere.
    assert {request.url.host for request in seen} == {"shop.invalid"}
    assert any(e["action"] == "agent_delivery_failed" for e in c.get("/api/audit", headers=ADMIN).json())


def test_a_tool_list_is_read_for_ten_pages_and_no_further(gateway):
    c, _ = gateway
    pages = []

    def endless(request):
        if request.method == "DELETE":
            return httpx.Response(204)
        data = json.loads(request.content)
        if data["method"] != "tools/list":
            return _answer(request)
        pages.append(data["params"].get("cursor"))
        return _answer(request, {"tools": [{"name": "lookup", "inputSchema": {"type": "object"}}],
                                 "nextCursor": f"page-{len(pages)}"})

    c.app.state.agents.transport = httpx.MockTransport(endless)
    reply = c.post(MCP, headers=bearer(grant(c)), json=rpc("tools/list"))
    assert reply.status_code == 502 and "lookup" not in reply.text
    assert pages == [None] + [f"page-{n}" for n in range(1, 10)]
