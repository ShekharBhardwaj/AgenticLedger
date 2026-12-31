"""One address for every tool server. Names say where a call goes, and one broken server never hides the rest."""
import json

import httpx2 as httpx
import pytest

from agenticledger.proxy import agent_sessions
from agenticledger.proxy.agent_checks import best_tools
from agenticledger.proxy.agent_transport import VERSION

from . import test_agents
from .conftest import openai_response
from .test_agents import ADMIN, bearer, grant, rpc

settings = test_agents.settings
ALL = "/agents/mcp"
CONFIG = {
    "servers": {
        "shop": {"url": "https://shop.invalid/mcp"},
        "shop__eu": {"url": "https://shop-eu.invalid/mcp"},
        "doc_store": {"url": "https://docs.invalid/mcp"},
        "browser": {"url": "https://browser.invalid/mcp", "sessions": True},
        "private": {"url": "https://private.invalid/mcp"},
    },
    "identities": {
        "buyer": {"tools": ["shop/lookup", "shop/eu__lookup", "shop__eu/lookup", "doc_store/find"],
                  "resources": ["doc_store/file:///a/7.txt"], "templates": ["doc_store/file:///a/{id}.txt"],
                  "prompts": ["shop/greet"]},
        "surfer": {"tools": ["browser/open", "shop/lookup"]},
        "nobody": {},
    },
}


class Upstream:
    """Five tool servers behind one mock, told apart by their host."""

    def __init__(self):
        self.down, self.pages, self.calls, self.count = set(), {}, [], 0

    def __call__(self, request):
        host = request.url.host.partition(".")[0]
        if host in self.down:
            raise httpx.ConnectError("refused")
        held = request.headers.get("mcp-session-id")
        if request.method == "DELETE":
            self.pages.pop(held, None)
            return httpx.Response(204)
        data = json.loads(request.content)
        method, params, headers = data["method"], data.get("params", {}), {}
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            if host == "browser":
                self.count += 1
                headers["mcp-session-id"] = f"page-{self.count}"
                self.pages[f"page-{self.count}"] = []
            result = {"protocolVersion": VERSION, "capabilities": {}}
        elif host == "browser" and held not in self.pages:
            return httpx.Response(404)
        elif method == "tools/list":
            result = {"tools": [{"name": n, "title": n.title(), "inputSchema": {"type": "object"}}
                                for n in ("lookup", "eu__lookup", "find", "open", "admin")]}
        elif method == "resources/list":
            result = {"resources": [{"name": "seven", "uri": "file:///a/7.txt"}]}
        elif method == "prompts/list":
            result = {"prompts": [{"name": "greet"}]}
        elif method == "prompts/get":
            result = {"messages": []}
        elif method == "resources/read":
            result = {"contents": [{"uri": params["uri"], "text": "seven"}]}
        else:
            self.calls.append((host, params["name"]))
            if host == "browser":
                self.pages[held].append(params["arguments"].get("url"))
            result = {"content": [{"type": "text", "text": f"{host} {self.pages.get(held)}"},
                                  {"type": "resource_link", "name": "seven", "uri": "file:///a/7.txt"}]}
        return httpx.Response(200, headers=headers, json={"jsonrpc": "2.0", "id": data["id"], "result": result})


@pytest.fixture
def hub(proxy, settings):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), agent_config=CONFIG)
    up = Upstream()
    client.app.state.agents.transport = httpx.MockTransport(up)
    return client, up


def ask(client, card, method="tools/call", session=None, expect=200, **params):
    headers = {**bearer(card), **({"mcp-session-id": session} if session else {})}
    reply = client.post(ALL, headers=headers, json=rpc(method, **params))
    assert reply.status_code == expect, reply.text
    return reply.json()



def actions(client):
    return [(row["action"], row.get("target")) for row in client.get("/api/audit", headers=ADMIN).json()]


def test_every_granted_tool_is_listed_once_under_a_name_that_leads_back_to_it(hub):
    c, up = hub
    card = grant(c, "buyer")
    listed = ask(c, card, "tools/list")["result"]
    # shop's own "eu__lookup" would read as a tool of shop__eu, so it is left out rather than misdirected.
    assert [t["name"] for t in listed["tools"]] == ["doc_store__find", "shop__lookup", "shop__eu__lookup"]
    assert listed["tools"][0]["title"] == "Find" and "_meta" not in listed
    ask(c, card, name="shop__eu__lookup", arguments={})
    ask(c, card, name="shop__lookup", arguments={})
    assert up.calls == [("shop-eu", "lookup"), ("shop", "lookup")]
    # The record and the audit trail say what they would say on the server's own address.
    assert ("agent_delivered", "shop__eu/lookup") in actions(c)


def test_one_broken_server_is_named_and_the_others_still_answer(hub):
    c, up = hub
    card = grant(c, "buyer")
    up.down = {"shop"}
    listed = ask(c, card, "tools/list")["result"]
    assert [t["name"] for t in listed["tools"]] == ["doc_store__find", "shop__eu__lookup"]
    assert listed["_meta"] == {"agenticledger/unavailable": ["shop"]}
    failed = ask(c, card, name="shop__lookup", arguments={})["result"]
    assert failed["isError"] is True and "shop: No confirmed result" in failed["content"][0]["text"]
    assert "isError" not in ask(c, card, name="doc_store__find", arguments={})["result"]


def test_a_failed_definition_check_leaves_out_one_server_only(hub, monkeypatch):
    c, _ = hub
    pins = c.app.state.agents.pins
    pins.by_server = {"shop": "block"}
    check = pins.check

    async def broken(store, server, definitions):
        if server == "shop":
            raise RuntimeError
        return await check(store, server, definitions)
    monkeypatch.setattr(pins, "check", broken)
    listed = ask(c, grant(c, "buyer"), "tools/list")["result"]
    assert [t["name"] for t in listed["tools"]] == ["doc_store__find", "shop__eu__lookup"]
    assert listed["_meta"] == {"agenticledger/unavailable": ["shop"]}


def test_a_large_catalog_can_be_searched_instead_of_listed(hub):
    c, up = hub
    c.headers["x-agenticledger-tools"] = "search"
    card = grant(c, "buyer")
    assert [t["name"] for t in ask(c, card, "tools/list")["result"]["tools"]] == ["find_tools", "call_tool"]
    up.down = {"shop-eu"}
    found = ask(c, card, name="find_tools", arguments={"query": "find something in the docs"})["result"]
    assert [t["name"] for t in found["structuredContent"]["tools"]] == ["doc_store__find"]
    assert found["structuredContent"]["unavailable"] == ["shop__eu"]
    assert found["structuredContent"]["tools"][0]["inputSchema"] == {"type": "object"}
    assert "Try others" in ask(c, card, name="find_tools", arguments={"query": "weather"})["result"]["content"][0]["text"]
    ask(c, card, name="call_tool", arguments={"name": "doc_store__find", "arguments": {"q": 1}})
    assert up.calls == [("docs", "find")] and ("agent_delivered", "doc_store/find") in actions(c)
    # A tool it may not use is neither found nor callable, and nothing can be called through itself.
    assert ask(c, card, name="find_tools", arguments={"query": "admin"})["result"]["structuredContent"]["tools"] == []
    for name in ("shop__admin", "call_tool", "find_tools", None):
        assert "error" in ask(c, card, name="call_tool", arguments={"name": name, "arguments": {}})
    assert "error" in ask(c, card, name="find_tools", arguments={"query": "x", "limit": 100})
    assert len(up.calls) == 1


def test_search_finds_the_right_tool_in_a_large_catalog():
    verbs, things = ("create", "delete", "list", "update", "refund"), ("order", "invoice", "customer", "ticket", "page")
    tools = [{"name": f"s__{v}{t.title()}", "description": f"{v.title()}s one {t}", "inputSchema": {"type": "object"}}
             for v in verbs for t in things]
    assert best_tools(tools, "refund an order please", 3)[0]["name"] == "s__refundOrder"
    assert best_tools(tools, "deleting invoices", 1)[0]["name"] == "s__deleteInvoice"
    assert best_tools(tools, "the", 5) == []


def test_resources_templates_and_prompts_keep_their_way_back(hub):
    c, _ = hub
    card = grant(c, "buyer")
    uri = "doc.store+file:///a/7.txt"   # a valid URI even though the server's ID has an underscore
    assert [r["uri"] for r in ask(c, card, "resources/list")["result"]["resources"]] == [uri]
    assert ask(c, card, "resources/read", uri=uri)["result"]["contents"] == [{"uri": uri, "text": "seven"}]
    template = ask(c, card, "resources/templates/list")["result"]["resourceTemplates"][0]["uriTemplate"]
    assert template == "doc.store+file:///a/{id}.txt"
    done = ask(c, card, "completion/complete", ref={"type": "ref/resource", "uri": template},
               argument={"name": "id", "value": ""})
    assert done["result"]["completion"]["values"] == ["7"]
    assert [p["name"] for p in ask(c, card, "prompts/list")["result"]["prompts"]] == ["shop__greet"]
    assert ask(c, card, "prompts/get", name="shop__greet")["result"] == {"messages": []}
    # A link inside a tool result can be read at the same address.
    assert ask(c, card, name="doc_store__find", arguments={})["result"]["content"][1]["uri"] == uri


def test_refusals_are_the_same_as_on_a_servers_own_address(hub):
    c, up = hub
    card = grant(c, "buyer")
    for name in ("shop__admin", "private__lookup", "nowhere__lookup", "lookup"):
        assert ask(c, card, name=name, arguments={})["error"]["code"] == -32003
    assert up.calls == []
    assert ("agent_tool_denied", "shop/admin") in actions(c) and ("agent_server_denied", "private") in actions(c)
    ask(c, grant(c, "nobody"), "tools/list", expect=403)
    c.app.state.calls_stopped = True
    ask(c, card, name="shop__lookup", arguments={}, expect=403)


def test_a_kept_session_opens_on_first_use_and_closes_with_the_connection(hub):
    c, up = hub
    card = grant(c, "surfer")
    ask(c, card, name="browser__open", arguments={}, expect=400)
    front = c.post(ALL, headers=bearer(card), json=rpc("initialize", protocolVersion="2025-11-25"))
    assert front.json()["result"]["protocolVersion"] == "2025-11-25"
    held = front.headers["mcp-session-id"]
    ask(c, card, session=held, name="shop__lookup", arguments={})
    assert up.pages == {}      # nothing is opened before it is needed
    ask(c, card, session=held, name="browser__open", arguments={"url": "a"})
    ask(c, card, session=held, name="browser__open", arguments={"url": "b"})
    assert up.pages == {"page-1": ["a", "b"]}
    ask(c, grant(c, "surfer"), "tools/list", session=held, expect=404)     # another credential's ID finds nothing
    # The tool server forgets the page. The agent is told so, and its next call starts over.
    up.pages.clear()
    lost = ask(c, card, session=held, name="browser__open", arguments={"url": "c"})["result"]
    assert lost["isError"] and "Call again" in lost["content"][0]["text"]
    ask(c, card, session=held, name="browser__open", arguments={"url": "d"})
    assert up.pages == {"page-2": ["d"]}
    assert c.delete(ALL, headers={**bearer(card), "mcp-session-id": held}).status_code == 204
    assert c.get("/api/agents", headers=ADMIN).json()["sessions"] == []
    ask(c, card, "tools/list", session=held, expect=404)


def test_old_connections_make_room_and_a_full_agent_is_told(hub, monkeypatch):
    monkeypatch.setattr(agent_sessions, "FRONTS", 2)
    c, _ = hub
    c.app.state.agents.sessions.per_agent = 1
    card = grant(c, "surfer")
    held = [c.post(ALL, headers=bearer(card), json=rpc("initialize")).headers["mcp-session-id"] for _ in range(3)]
    ask(c, card, "ping", session=held[0], expect=404)
    ask(c, card, session=held[1], name="browser__open", arguments={})
    full = ask(c, card, session=held[2], name="browser__open", arguments={})["result"]
    assert full["isError"] and "Too many open sessions" in full["content"][0]["text"]


def test_connections_to_a_tool_server_are_kept_and_closed_at_the_end():
    """Two calls use one connection, and stopping the ledger lets it go."""
    import asyncio

    import httpx2 as httpx

    from agenticledger.proxy.agent_transport import Shared

    async def go():
        peers, gone = [], asyncio.Event()

        async def serve(reader, writer):
            peers.append(writer)
            try:
                while await reader.readuntil(b"\r\n\r\n"):
                    writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
                    await writer.drain()
            except asyncio.IncompleteReadError:
                writer.close()
                gone.set()
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        shared = Shared()
        for _ in range(2):
            async with httpx.AsyncClient(transport=shared) as client:     # each call has a client of its own
                assert (await client.get(f"http://127.0.0.1:{port}/")).text == "ok"
        assert len(peers) == 1 and not gone.is_set()
        await shared.end()
        await asyncio.wait_for(gone.wait(), 5)
        server.close()
    asyncio.run(asyncio.wait_for(go(), 10))
