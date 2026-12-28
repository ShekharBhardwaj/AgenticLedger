"""A tool server that opts in keeps one session open behind the gateway, and every call in it is still checked."""
import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2 as httpx
import pytest

from agenticledger.proxy import agent_sessions
from agenticledger.proxy.agent_transport import VERSION
from agenticledger.proxy.agents import AgentGateway

from . import test_agents
from .conftest import openai_response
from .test_agents import ADMIN, BASE, bearer, grant, rpc

settings = test_agents.settings

WEB = "/agents/mcp/browser"
CONFIG = {
    "servers": {
        "browser": {"url": "https://browser.invalid/mcp", "sessions": True, "session_minutes": 15,
                    "timeout_seconds": 120},
        "shop": {"url": "https://shop.invalid/mcp"},
    },
    "identities": {
        "surfer": {"tools": ["browser/open", "browser/click", "browser/read", "shop/lookup"]},
        "reader": {"tools": ["browser/read"]},
    },
}
MISSION = {"x-agenticledger-session-id": "mission-9", "x-agenticledger-run-id": "run-9"}


class Browser:
    """A tool server that keeps one page for each of its sessions, as a browser tool does."""

    def __init__(self):
        self.pages, self.seen, self.opened, self.broken = {}, [], 0, None

    def __call__(self, request):
        held = request.headers.get("mcp-session-id")
        data = json.loads(request.content) if request.content else {}
        method = data.get("method")
        self.seen.append((request.method if request.method == "DELETE" else method, held,
                          (data.get("params") or {}).get("name")))
        if request.method == "DELETE":
            self.pages.pop(held, None)
            return httpx.Response(204)
        if method == "initialize":
            self.opened += 1
            held = f"upstream-session-{self.opened}"
            self.pages[held] = {"url": None, "clicks": 0}
            return httpx.Response(200, headers={"mcp-session-id": held}, json={
                "jsonrpc": "2.0", "id": data["id"], "result": {"protocolVersion": VERSION, "capabilities": {}}})
        if held not in self.pages:
            return httpx.Response(404)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            result = {"tools": [{"name": name, "inputSchema": {"type": "object"}}
                                for name in ("open", "click", "read", "close_everything")]}
        else:
            if self.broken:
                raise self.broken
            page, tool = self.pages[held], data["params"]["name"]
            if tool == "open":
                page.update(url=data["params"]["arguments"]["url"], clicks=0)
            elif tool == "click":
                page["clicks"] += 1
            result = {"content": [{"type": "text", "text": f"{page['url']} after {page['clicks']} clicks"}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "result": result})


@pytest.fixture
def web(proxy, settings, monkeypatch):
    monkeypatch.setattr(agent_sessions, "SWEEP_SECONDS", 0.05)

    def make(config=CONFIG):
        client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), agent_config=config)
        browser = Browser()
        client.app.state.agents.transport = httpx.MockTransport(browser)
        return client, browser
    return make


def start(client, card, expect=200):
    reply = client.post(WEB, headers=bearer(card), json=rpc("initialize"))
    assert reply.status_code == expect, reply.text
    return reply.headers.get("mcp-session-id")


def use(client, card, session, tool="read", labels=MISSION, **arguments):
    headers = {**bearer(card), **labels, **({"mcp-session-id": session} if session else {})}
    return client.post(WEB, headers=headers, json=rpc(name=tool, arguments=arguments))


def text(reply):
    assert reply.status_code == 200, reply.text
    return reply.json()["result"]["content"][0]["text"]


def until(check, seconds=3):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


def audit(client):
    return [(row["action"], row.get("target"), row.get("details") or "")
            for row in client.get("/api/audit", headers=ADMIN).json()]


def sessions(client):
    return client.get(BASE, headers=ADMIN).json()["sessions"]


def test_the_browser_is_still_open_between_calls(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org")) == "https://example.org after 0 clicks"
    assert text(use(c, card, session, "click")) == "https://example.org after 1 clicks"
    assert text(use(c, card, session, "read")) == "https://example.org after 1 clicks"
    # One session with the tool server, opened once, for all three calls.
    assert [step[0] for step in browser.seen] == [
        "initialize", "notifications/initialized", "tools/call", "tools/call", "tools/call"]
    assert {step[1] for step in browser.seen[1:]} == {"upstream-session-1"}
    # The two IDs are different values, and neither crosses the gateway.
    assert session and "upstream" not in session and len(session) >= 32
    assert session not in json.dumps(browser.seen)
    listed = c.post(WEB, headers={**bearer(card), "mcp-session-id": session}, json=rpc("tools/list"))
    assert "upstream-session" not in listed.text + json.dumps(dict(listed.headers))
    assert [tool["name"] for tool in listed.json()["result"]["tools"]] == ["open", "click", "read"]
    # The operator sees the session by a reference of the ledger's own, never by either ID.
    (row,) = sessions(c)
    assert (row["agent"], row["server"], row["calls"], row["busy"]) == ("surfer", "browser", 4, False)
    page = c.get(BASE, headers=ADMIN).text
    assert session not in page and "upstream-session" not in page
    # Each call's record names the session it used, so a reader knows they shared one browser.
    records = c.get("/api/sessions/mission-9/gateway-calls", headers=ADMIN).json()
    assert {r["tool_session"] for r in records} == {row["ref"]} and len(records) == 3
    steps = c.get("/api/traces/mission-9/steps", headers=ADMIN).json()["steps"]
    assert {s["detail"]["gateway"]["tool_session"] for s in steps if s["detail"].get("gateway")} == {row["ref"]}
    report = c.get("/export/mission-9/report", headers=ADMIN).text
    assert "Kept session" in report and row["ref"] in report and session not in report
    log = audit(c)
    assert ("agent_session_open", "browser") in [(a, t) for a, t, _ in log]
    assert session not in json.dumps(log) and "session=" + row["ref"] in json.dumps(log)


def test_a_server_without_sessions_behaves_as_before(web):
    c, browser = web()
    card = grant(c, "surfer")
    hello = c.post("/agents/mcp/shop", headers=bearer(card), json=rpc("initialize"))
    assert hello.status_code == 200 and "mcp-session-id" not in hello.headers
    # A stray session header is ignored, and each call opens and closes its own session.
    reply = c.post("/agents/mcp/shop", headers={**bearer(card), "mcp-session-id": "anything"},
                   json=rpc(name="lookup"))
    assert reply.status_code == 200
    assert [step[0] for step in browser.seen] == ["initialize", "notifications/initialized", "tools/call", "DELETE"]
    assert sessions(c) == []
    assert c.delete("/agents/mcp/shop", headers={**bearer(card), "mcp-session-id": "anything"}).status_code == 404
    assert c.get("/agents/mcp/shop").headers["allow"] == "POST"
    assert c.get(WEB).headers["allow"] == "POST, DELETE"


def test_a_session_belongs_to_one_credential(web):
    c, browser = web()
    surfer, again, reader = grant(c, "surfer"), grant(c, "surfer"), grant(c, "reader")
    session = start(c, surfer)
    assert text(use(c, surfer, session, "open", url="https://example.org"))
    # Another agent, and another credential of the same agent, find nothing behind the ID.
    for card in (reader, again):
        refused = use(c, card, session, "read")
        assert refused.status_code == 404 and "upstream" not in refused.text
        assert c.delete(WEB, headers={**bearer(card), "mcp-session-id": session}).status_code == 404
    assert [step[0] for step in browser.seen].count("tools/call") == 1
    assert [a for a, _, d in audit(c) if "no_such_session" in d] == ["agent_session_refused"] * 2
    # The owner still has it.
    assert text(use(c, surfer, session, "read")) == "https://example.org after 0 clicks"
    # A refused attempt is on the record, with nothing sent.
    records = c.get("/api/sessions/mission-9/gateway-calls", headers=ADMIN).json()
    assert [(r["agent"], r["outcome"], r["reason"]) for r in records][1:3] == [
        ("reader", "failed", "session_ended"), ("surfer", "failed", "session_ended")]


def test_a_session_must_be_started_first(web):
    c, browser = web()
    card = grant(c, "surfer")
    missing = use(c, card, None, "read")
    assert missing.status_code == 400 and "initialize" in missing.text
    assert use(c, card, "made-up", "read").status_code == 404
    assert c.post(WEB, headers=bearer(card), json=rpc("ping")).status_code == 200
    assert browser.seen == []


def test_the_client_closes_its_session(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    assert c.delete(WEB, headers={**bearer(card), "mcp-session-id": session}).status_code == 204
    # The tool server is told, with its own ID.
    assert until(lambda: ("DELETE", "upstream-session-1", None) in browser.seen)
    assert use(c, card, session, "read").status_code == 404 and sessions(c) == []
    assert [d for a, _, d in audit(c) if a == "agent_session_close"][0].endswith("reason=client calls=1")
    # A session that never made a call has nothing to tell the tool server.
    unused = start(c, card)
    assert c.delete(WEB, headers={**bearer(card), "mcp-session-id": unused}).status_code == 204
    assert [step[0] for step in browser.seen].count("DELETE") == 1


def test_an_unused_session_ends_by_itself(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    (held,) = c.app.state.agents.sessions.open.values()
    assert held.idle == 15 * 60
    held.idle = 0.1
    assert until(lambda: sessions(c) == [])
    assert until(lambda: ("DELETE", "upstream-session-1", None) in browser.seen)
    assert use(c, card, session, "read").status_code == 404
    assert any(a == "agent_session_close" and "reason=idle" in d for a, _, d in audit(c))


def test_a_revoked_credential_ends_its_sessions(web):
    c, browser = web()
    card, other = grant(c, "surfer"), grant(c, "reader")
    session, kept = start(c, card), start(c, other)
    assert text(use(c, card, session, "open", url="https://example.org"))
    assert c.delete("/api/tokens/" + card["token_id"], headers=ADMIN).status_code == 200
    # The next call is refused at once. The session itself is ended a moment later.
    assert use(c, card, session, "read").status_code == 403
    assert until(lambda: [row["agent"] for row in sessions(c)] == ["reader"])
    assert until(lambda: ("DELETE", "upstream-session-1", None) in browser.seen)
    assert any(a == "agent_session_close" and "reason=credential" in d for a, _, d in audit(c))
    assert text(use(c, other, kept, "read")) == "None after 0 clicks"


def test_stop_all_ends_every_session_and_starts_none(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    assert c.post("/api/stop", headers=ADMIN).is_success
    assert use(c, card, session, "click").status_code == 403
    start(c, card, expect=403)
    assert until(lambda: sessions(c) == [])
    assert any(a == "agent_session_close" and "reason=stop" in d for a, _, d in audit(c))
    assert c.delete("/api/stop", headers=ADMIN).is_success
    # The stopped session does not come back. The agent starts again.
    assert use(c, card, session, "read").status_code == 404
    assert text(use(c, card, start(c, card), "read")) == "None after 0 clicks"


def test_every_call_in_a_session_is_still_checked(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    # A tool the agent has no grant for, inside a session it holds.
    denied = use(c, card, session, "close_everything")
    assert denied.status_code == 200 and denied.json()["error"]["message"] == "Access denied."
    # A stopped run, inside a session it holds.
    assert c.post("/v1/chat/completions", headers=MISSION,
                  json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}).status_code == 200
    assert c.post("/api/runs/run-9/stop", headers=ADMIN).status_code == 200
    assert use(c, card, session, "click").status_code == 403
    assert c.delete("/api/runs/run-9/stop", headers=ADMIN).status_code == 200
    assert [step[2] for step in browser.seen if step[0] == "tools/call"] == ["open"]
    # The session is untouched by the refusals.
    assert text(use(c, card, session, "read")) == "https://example.org after 0 clicks"
    records = c.get("/api/sessions/mission-9/gateway-calls", headers=ADMIN).json()
    assert [(r["tool"], r["outcome"], r["reason"]) for r in records] == [
        ("open", "delivered", None), ("close_everything", "denied", "not_granted"),
        ("click", "stopped", "run_stopped"), ("read", "delivered", None)]
    # A call refused inside a session still names the session it was made in.
    assert len({r["tool_session"] for r in records}) == 1 and records[0]["tool_session"]


def test_each_agent_holds_a_small_number_of_sessions(web):
    c, browser = web({**CONFIG, "sessions_per_agent": 2})
    card, other = grant(c, "surfer"), grant(c, "reader")
    first, _ = start(c, card), start(c, card)
    refused = c.post(WEB, headers=bearer(card), json=rpc("initialize"))
    assert refused.status_code == 429 and "mcp-session-id" not in refused.headers
    assert any(a == "agent_session_refused" and "reason=limit" in d for a, _, d in audit(c))
    # The limit is each agent's own.
    assert start(c, other)
    assert c.delete(WEB, headers={**bearer(card), "mcp-session-id": first}).status_code == 204
    assert start(c, card)
    assert c.get(BASE, headers=ADMIN).json()["sessions_per_agent"] == 2


def test_a_session_the_tool_server_dropped_is_gone_and_nothing_is_repeated(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    browser.pages.clear()   # the tool server restarted
    gone = use(c, card, session, "click")
    assert gone.status_code == 404 and "Start a new one" in gone.text
    # The call went out once and was not tried again in a new session.
    assert [step[0] for step in browser.seen] == ["initialize", "notifications/initialized", "tools/call",
                                                  "tools/call"]
    assert sessions(c) == [] and use(c, card, session, "read").status_code == 404
    records = c.get("/api/sessions/mission-9/gateway-calls", headers=ADMIN).json()
    assert [(r["outcome"], r["reason"]) for r in records] == [
        ("delivered", None), ("failed", "session_lost"), ("failed", "session_ended")]
    assert any(a == "agent_session_lost" for a, _, _ in audit(c))
    # The client starts a new session, with a new page.
    assert text(use(c, card, start(c, card), "read")) == "None after 0 clicks"


def test_a_failed_call_leaves_the_session_for_the_agent_to_judge(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    browser.broken = httpx.ReadTimeout("slow")
    assert use(c, card, session, "click").status_code == 502
    browser.broken = None
    # The failed call is on the record, the session is still listed, and nothing was closed.
    assert records(c)[-1][:3] == ("click", "failed", "no_confirmed_result")
    assert [row["ref"] for row in sessions(c)] == [records(c)[-1][3]]
    assert not any(step[0] == "DELETE" for step in browser.seen)
    assert text(use(c, card, session, "read")) == "https://example.org after 0 clicks"
    assert [step[0] for step in browser.seen].count("initialize") == 1


def test_calls_in_a_session_take_turns_and_an_ending_never_cuts_one(web):
    c, browser = web()
    order = []

    async def slow(request):
        name = (json.loads(request.content).get("params") or {}).get("name") if request.content else None
        if request.method == "DELETE":
            order.append("told")
        elif name == "click":
            order.append("click starts")
            await asyncio.sleep(0.4)
            order.append("click ends")
        elif name == "read":
            order.append("read")
        return browser(request)

    c.app.state.agents.transport = httpx.MockTransport(slow)
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    with ThreadPoolExecutor(2) as pool:
        # A second call in the same session waits for the first.
        clicking = pool.submit(use, c, card, session, "click")
        assert until(lambda: "click starts" in order)
        reading = pool.submit(use, c, card, session, "read")
        assert text(clicking.result()) == "https://example.org after 1 clicks"
        assert text(reading.result()) == "https://example.org after 1 clicks"
        assert order == ["click starts", "click ends", "read"]
        # An operator closes the session while a call is running. That call finishes. The one waiting
        # behind it is told the session has ended, and only then does the tool server hear of the ending.
        order.clear()
        clicking = pool.submit(use, c, card, session, "click")
        assert until(lambda: "click starts" in order)
        (row,) = sessions(c)
        assert row["busy"] is True
        reading = pool.submit(use, c, card, session, "read")
        time.sleep(0.05)
        assert c.delete(f"{BASE}/sessions/{row['ref']}", headers=ADMIN).json() == {"closed": True}
        assert text(clicking.result()) == "https://example.org after 2 clicks"
        assert reading.result().status_code == 404
    assert until(lambda: order == ["click starts", "click ends", "told"])
    records = c.get("/api/sessions/mission-9/gateway-calls", headers=ADMIN).json()
    assert [(r["tool"], r["outcome"], r["reason"]) for r in records][-2:] == [
        ("click", "delivered", None), ("read", "failed", "session_ended")]


def test_an_operator_closes_one_session(web):
    c, browser = web()
    card = grant(c, "surfer")
    session, other = start(c, card), start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    ref = next(row["ref"] for row in sessions(c) if row["calls"] == 1)
    assert c.delete(f"{BASE}/sessions/{ref}", headers=bearer(card)).status_code in (401, 403)
    assert c.delete(f"{BASE}/sessions/{ref}", headers=ADMIN).json() == {"closed": True}
    assert c.delete(f"{BASE}/sessions/{ref}", headers=ADMIN).status_code == 404
    assert use(c, card, session, "read").status_code == 404
    assert text(use(c, card, other, "read")) == "None after 0 clicks"
    closed = [d for a, _, d in audit(c) if a == "agent_session_close"]
    assert len(closed) == 1 and "reason=operator" in closed[0] and "agent=surfer" in closed[0]
    assert c.get("/api/audit/verify", headers=ADMIN).json()["ok"]


def test_shutdown_tells_the_tool_servers(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    held = c.app.state.agents.sessions
    c.__exit__(None, None, None)
    assert ("DELETE", "upstream-session-1", None) in browser.seen
    assert held.open == {}


def test_session_settings_are_checked(settings):
    def build(**server):
        return AgentGateway({"servers": {"browser": {"url": "https://browser.invalid/mcp", **server}}}, True, True)

    kept = build(sessions=True, session_minutes=2).server_rows()[0]
    assert (kept["sessions"], kept["session_minutes"]) == (True, 2)
    assert build().server_rows()[0]["session_minutes"] is None
    for bad in ({"sessions": "yes"}, {"sessions": True, "session_minutes": 0},
                {"sessions": True, "session_minutes": 1441}, {"session_minutes": 5},
                {"sessions": False, "session_minutes": 5}):
        with pytest.raises(ValueError, match="sessions|session_minutes"):
            build(**bad)
    for bad in (0, 65, "8", 2.5, True):
        with pytest.raises(ValueError, match="sessions_per_agent"):
            AgentGateway({"sessions_per_agent": bad}, True, True)
    # Only a tool server keeps sessions. An inbox takes one message at a time.
    with pytest.raises(ValueError):
        AgentGateway({"identities": {"billing": {"inbox": {
            "url": "https://billing.invalid/inbox", "key_env": "AGENTICLEDGER_AGENT_SECRET_BILLING",
            "sessions": True}}}}, True, True)


def test_a_real_tool_server_keeps_its_state_across_calls(proxy, settings):
    """Over real HTTP on this machine: one connection of state, three calls, one handshake."""
    state, seen = {}, []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_DELETE(self):
            seen.append("DELETE")
            state.pop(self.headers["Mcp-Session-Id"], None)
            self.send_response(204)
            self.end_headers()

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-length"])))
            method, held = body.get("method"), self.headers["Mcp-Session-Id"]
            seen.append(method)
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            extra = {}
            if method == "initialize":
                state["real-1"] = []
                result, extra = {"protocolVersion": VERSION}, {"Mcp-Session-Id": "real-1"}
            elif held not in state:
                self.send_response(404)
                self.end_headers()
                return
            else:
                state[held].append(body["params"]["name"])
                result = {"content": [{"type": "text", "text": ",".join(state[held])}]}
            data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in extra.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = json.loads(json.dumps(CONFIG))
            config["servers"]["browser"].update(url=f"http://localhost:{server.server_port}/mcp", local=True)
            c = proxy(agent_config=config)
            card = grant(c, "surfer")
            session = start(c, card)
            assert [text(use(c, card, session, tool)) for tool in ("open", "click", "read")] == [
                "open", "open,click", "open,click,read"]
            assert c.delete(WEB, headers={**bearer(card), "mcp-session-id": session}).status_code == 204
            assert until(lambda: seen[-1] == "DELETE")
            assert seen == ["initialize", "notifications/initialized", "tools/call", "tools/call", "tools/call",
                            "DELETE"]
        finally:
            server.shutdown()
            thread.join(timeout=3)


def records(client, session="mission-9"):
    return [(row["tool"], row["outcome"], row["reason"], row["tool_session"])
            for row in client.get(f"/api/sessions/{session}/gateway-calls", headers=ADMIN).json()]


def test_only_a_call_sent_to_the_tool_server_counts_as_use(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    (held,) = c.app.state.agents.sessions.open.values()
    held.used = long_ago = time.time() - 500
    # A ping, a refused call and a wrong owner all present the session ID. None of them is use.
    with_id = {**bearer(card), "mcp-session-id": session}
    assert c.post(WEB, headers=with_id, json=rpc("ping")).status_code == 200
    assert use(c, card, session, "close_everything").json()["error"]["message"] == "Access denied."
    assert use(c, grant(c, "reader"), session).status_code == 404
    assert held.used == long_ago
    # So a client that only pings cannot hold a browser open: the session ends as unused.
    held.idle = 60
    assert until(lambda: sessions(c) == [])
    assert ("agent_session_close", "browser") in [(a, t) for a, t, d in audit(c) if "reason=idle" in d]
    # A delivered call does move the clock.
    session = start(c, card)
    (held,) = c.app.state.agents.sessions.open.values()
    held.used = long_ago
    assert text(use(c, card, session, "open", url="https://example.org"))
    assert held.used > long_ago + 400
    # A ping with an ID that is gone is still answered. It opens nothing.
    assert c.post(WEB, headers={**bearer(card), "mcp-session-id": "gone"}, json=rpc("ping")).status_code == 200


def test_the_ledger_holds_a_fixed_number_of_sessions_in_all(web, monkeypatch):
    monkeypatch.setattr(agent_sessions, "TOTAL", 1)
    c, _ = web()
    start(c, grant(c, "surfer"))
    # Another agent, well inside its own limit, is refused: the ledger is full.
    start(c, grant(c, "reader"), expect=429)
    assert ("agent_session_refused", "browser") in [(a, t) for a, t, d in audit(c) if "reason=limit" in d]
    assert len(sessions(c)) == 1


def test_an_expired_credential_ends_its_sessions(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    real = c.app.state.store.list_tokens

    async def expired():
        return [dict(row, expires_at=time.time() - 1) if row["token_id"] == card["token_id"] else row
                for row in await real()]

    c.app.state.store.list_tokens = expired
    assert until(lambda: sessions(c) == [])
    assert any(a == "agent_session_close" and "reason=credential" in d for a, _, d in audit(c))
    assert until(lambda: ("DELETE", "upstream-session-1", None) in browser.seen)


def test_a_kept_session_stops_when_its_local_server_name_leads_elsewhere(proxy, settings, monkeypatch):
    monkeypatch.setattr(agent_sessions, "SWEEP_SECONDS", 0.05)
    config = json.loads(json.dumps(CONFIG))
    config["servers"]["browser"].update(url="http://browser:8931/mcp", local=True)
    c = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), agent_config=config)
    browser = Browser()
    c.app.state.agents.transport = httpx.MockTransport(browser)
    points_to = {"now": ["10.0.0.5"]}

    async def lookup(host, port):
        return points_to["now"]

    c.app.state.agents.resolve = lookup
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    before = len(browser.seen)
    assert before > 0
    # The name now leads to a public address. Nothing more is sent there, and the session is over.
    points_to["now"] = ["93.184.216.34"]
    assert use(c, card, session, "click").status_code == 502
    assert len(browser.seen) == before
    ref = records(c)[0][3]
    assert records(c)[-1] == ("click", "failed", "destination_not_local", ref)
    assert until(lambda: sessions(c) == [])
    assert any(a == "agent_session_close" and "reason=not_local" in d for a, _, d in audit(c))
    assert use(c, card, session, "click").status_code == 404


def test_the_sweep_survives_a_database_error(web):
    c, _ = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    store, tried = c.app.state.store, {"times": 0, "down": True}
    real = store.list_tokens

    async def flaky():
        tried["times"] += 1
        if tried["down"]:
            raise OSError("database is down")
        return await real()

    store.list_tokens = flaky
    assert until(lambda: tried["times"] >= 3)
    assert len(c.app.state.agents.sessions.open) == 1
    # Once the database answers again, endings work as before.
    tried["down"] = False
    next(iter(c.app.state.agents.sessions.open.values())).idle = 0
    assert until(lambda: sessions(c) == [])


def test_a_session_that_cannot_be_audited_is_not_opened(web):
    c, _ = web()
    card = grant(c, "surfer")
    store = c.app.state.store
    real = store.add_audit

    async def broken(entry, **more):
        if entry.get("action") == "agent_session_open":
            raise OSError("disk full")
        return await real(entry, **more)

    store.add_audit = broken
    reply = c.post(WEB, headers=bearer(card), json=rpc("initialize"))
    assert reply.status_code == 503 and "mcp-session-id" not in reply.headers
    assert c.app.state.agents.sessions.open == {}
    # Nothing was left holding one of the agent's places.
    store.add_audit = real
    assert start(c, card)


def test_the_limit_is_the_agents_however_many_credentials_it_holds(web):
    c, _ = web({**CONFIG, "sessions_per_agent": 2})
    one, two = grant(c, "surfer"), grant(c, "surfer")
    first = start(c, one)
    start(c, two)
    # A third credential does not buy a third session.
    start(c, grant(c, "surfer"), expect=429)
    # The session is still one credential's own: the agent's other credential cannot use it.
    assert use(c, two, first).status_code == 404
    assert c.delete(WEB, headers={**bearer(one), "mcp-session-id": first}).status_code == 204
    assert start(c, two)


def test_the_tool_server_is_told_even_when_the_ending_cannot_be_written(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    store = c.app.state.store
    real = store.add_audit

    async def broken(entry, **more):
        if entry.get("action") == "agent_session_close":
            raise OSError("disk full")
        return await real(entry, **more)

    store.add_audit = broken
    c.delete(WEB, headers={**bearer(card), "mcp-session-id": session})
    assert until(lambda: ("DELETE", "upstream-session-1", None) in browser.seen)
    assert c.app.state.agents.sessions.open == {}


def test_a_handshake_that_failed_part_way_is_dropped_before_a_new_one(web):
    c, browser = web()
    card = grant(c, "surfer")
    inner, state = browser.__call__, {"fail": True}

    def flaky(request):
        data = json.loads(request.content) if request.content else {}
        if state["fail"] and data.get("method") == "notifications/initialized":
            state["fail"] = False
            return httpx.Response(500)
        return inner(request)

    c.app.state.agents.transport = httpx.MockTransport(flaky)
    session = start(c, card)
    # The tool server gave a session ID, then the handshake broke. The call fails and the session stays.
    assert use(c, card, session, "open", url="https://example.org").status_code == 502
    assert len(sessions(c)) == 1
    # The next call starts again, and the tool server is told to drop what it had begun.
    assert text(use(c, card, session, "open", url="https://example.org")) == "https://example.org after 0 clicks"
    assert ("DELETE", "upstream-session-1", None) in browser.seen
    assert [seen for seen in browser.seen if seen[2] == "open"][-1][1] == "upstream-session-2"


def test_a_call_that_waits_past_its_time_limit_fails_and_leaves_the_session(web, monkeypatch):
    config = json.loads(json.dumps(CONFIG))
    config["servers"]["browser"]["timeout_seconds"] = 1
    c, browser = web(config)
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    (held,) = c.app.state.agents.sessions.open.values()

    async def hold():
        await held.lock.acquire()

    c.portal.call(hold)
    try:
        # Another call holds the session for longer than this call may wait.
        assert use(c, card, session, "click").status_code == 502
    finally:
        c.portal.call(lambda: held.lock.release())
    assert records(c)[-1][:3] == ("click", "failed", "no_confirmed_result")
    assert text(use(c, card, session, "click")) == "https://example.org after 1 clicks"


def test_a_list_inside_a_session_the_tool_server_dropped_ends_it_too(web):
    c, browser = web()
    card = grant(c, "surfer")
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    browser.pages.clear()
    listed = c.post(WEB, headers={**bearer(card), "mcp-session-id": session}, json=rpc("tools/list"))
    assert listed.status_code == 404
    assert sessions(c) == []
    assert any(a == "agent_session_lost" for a, _, _ in audit(c))


def test_a_request_for_another_protocol_version_is_refused(web):
    c, _ = web()
    card = grant(c, "surfer")
    reply = c.post(WEB, headers={**bearer(card), "mcp-protocol-version": "1999-01-01"}, json=rpc("initialize"))
    assert reply.status_code == 400 and sessions(c) == []


def test_a_tool_server_that_will_not_answer_cannot_hold_up_shutdown(web):
    c, browser = web()
    card = grant(c, "surfer")
    inner, asked = browser.__call__, []

    async def stuck(request):
        if request.method == "DELETE":
            asked.append(request.headers["mcp-session-id"])
            await asyncio.sleep(60)
        return inner(request)

    # A session talks through the connection it was opened with, so the stand-in goes in first.
    c.app.state.agents.transport = httpx.MockTransport(stuck)
    session = start(c, card)
    assert text(use(c, card, session, "open", url="https://example.org"))
    held = c.app.state.agents.sessions
    began = time.monotonic()
    c.__exit__(None, None, None)
    # The tool server was told, and the ledger did not wait for an answer that never came.
    assert asked == ["upstream-session-1"] and time.monotonic() - began < 5
    assert held.open == {} and not held._releasing
