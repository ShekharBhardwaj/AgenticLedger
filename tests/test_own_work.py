"""With AGENTICLEDGER_MEMBERS_SEE=own, a member sees their own work and their projects, and
nothing of anybody else's through any address the ledger answers."""
import json

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from agenticledger.idp import DEFAULT_CLIENT_ID, LocalIdP
from agenticledger.proxy.oidc import OIDCConfig, parse_role_map, parse_scope_map
from agenticledger.proxy.people import members_see

from .conftest import openai_response, visitor
from .test_oidc import ISSUER, sign_in

SAME = {"sec-fetch-site": "same-origin"}
ROLES = "ledger-admins=admin,ledger-editors=editor,ledger-viewers=viewer"
AGENTS = {"preview_only": False, "servers": {"mail": {"url": "https://mail.example/mcp"}},
          "identities": {"helper": {"tools": ["mail/send"]}}}


class World:
    def __init__(self, proxy, **more):
        idp = LocalIdP(issuer=ISSUER)
        idp.users["carol"] = ["ledger-editors"]
        idp.users["erin"] = ["ledger-editors"]
        idp.users["frank"] = ["ledger-editors", "team-x"]
        self.client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), **{
            "personal_keys": True, "members_see_own": True, "agent_config": AGENTS,
            "oidc_config": OIDCConfig(issuer=ISSUER, client_id=DEFAULT_CLIENT_ID, role_map=parse_role_map(ROLES),
                                      scope_map=parse_scope_map("team-x=x"), public_url="http://testserver"), **more})
        self.idp_app = idp.app()
        self.client.app.state.oidc.transport = httpx.ASGITransport(app=self.idp_app)
        self.alice = self.person("alice")

    def person(self, name):
        browser = visitor(self.client, headers=SAME)
        assert sign_in(browser, TestClient(self.idp_app), name).status_code == 302
        browser.who = browser.get("/api/whoami").json()
        browser.key = browser.post("/api/me/keys", json={"name": "k"}).json()["token"]
        browser.agent = self.alice.post("/api/agents/helper/credentials", json={
            "hours": 1, "person_id": browser.who["person_id"]}).json()["token"] if name != "alice" else ""
        return browser

    def call(self, who, session, run=None, text="hello", **headers):
        done = self.client.post("/v1/chat/completions", json={
            "model": "gpt-4o", "messages": [{"role": "user", "content": text}]}, headers={
            "x-agenticledger-session-id": session, **({"x-agenticledger-run-id": run} if run else {}),
            **({"x-agenticledger-ingest-key": who.key} if who else {}), **headers})
        assert done.status_code == 200, done.text
        return done.headers["x-agenticledger-action-id"]

    def tool(self, who, session, tool="wipe", **headers):
        self.client.post("/agents/mcp/mail", headers={
            "authorization": "Bearer " + who.agent, "accept": "application/json, text/event-stream",
            "x-agenticledger-session-id": session, **headers},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}})

    def hook(self, who, session, text):
        assert self.client.post("/v1/hooks/claude-code", headers={"x-agenticledger-ingest-key": who.key} if who else {},
                                json={"hook_event_name": "PostToolUse", "session_id": session, "tool_name": text,
                                      "tool_use_id": text, "tool_input": {}}).status_code == 200


@pytest.fixture
def world(proxy):
    return World(proxy)


def ids(browser, kind="sessions"):
    return {row[kind[:-1] + "_id"] for row in browser.get(f"/api/{kind}").json()}


def mcp(browser, name, **arguments):
    answer = browser.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": name, "arguments": arguments}})
    return json.dumps(answer.json())


def test_the_setting_is_read_strictly():
    assert members_see("own") and members_see(" OWN ") and not members_see("") and not members_see("all")
    with pytest.raises(ValueError):
        members_see("mine")


def test_members_see_their_own_work_and_an_administrator_sees_all(world):
    carol, erin = world.person("carol"), world.person("erin")
    mine = world.call(carol, "s-carol", "r-carol", "a private question")
    world.call(erin, "s-erin", "r-erin", "another private question")
    world.call(None, "s-nobody", "r-nobody")
    world.tool(carol, "s-carol")
    world.hook(carol, "s-carol", "CarolTool")
    world.tool(carol, "s-tools-only")
    world.hook(carol, "s-hooks-only", "CarolTool")
    assert ids(carol) == {"s-carol", "s-tools-only", "s-hooks-only"} and ids(erin) == {"s-erin"}
    assert ids(carol, "runs") == {"r-carol"} and ids(erin, "runs") == {"r-erin"}
    assert {"s-carol", "s-erin", "s-nobody"} <= ids(world.alice)
    # Their own work is whole: every page of it opens.
    for path in ("/session/s-carol", "/export/s-carol", "/export/s-carol/report", "/api/sessions/s-carol/events",
                 "/api/sessions/s-carol/tools", "/api/traces/s-carol/steps", "/api/sessions/s-carol/gateway-calls",
                 "/api/traces/s-tools-only/steps", "/api/traces/s-hooks-only/steps",
                 "/api/runs/r-carol", "/api/runs/r-carol/calls", "/api/runs/r-carol/iterations", "/explain/" + mine):
        assert carol.get(path).status_code == 200, path
    assert len(carol.get("/api/sessions/s-carol/events").json()) == 1
    assert [r["session_id"] for r in carol.get("/api/search?q=private").json()] == ["s-carol"]
    assert len(carol.get("/api/gateway-calls?q=wipe").json()) == 2
    assert "s-carol" in mcp(carol, "list_sessions") and "r-carol" in mcp(carol, "list_runs")
    assert carol.get("/api/reports").json()["totals"]["call_count"] == 1
    assert world.alice.get("/api/reports").json()["totals"]["call_count"] == 3
    who = carol.get("/api/whoami").json()
    assert who["own_only"] is True and who["projects"] == []
    assert world.alice.get("/api/whoami").json()["own_only"] is False


def test_nothing_of_another_person_comes_back_from_any_address(world):
    carol, erin = world.person("carol"), world.person("erin")
    world.call(carol, "s-carol", "r-carol")
    action = world.call(erin, "marker-session", "marker-run", "marker-text",
                        **{"x-agenticledger-agent-name": "marker-agent", "x-agenticledger-user-id": "marker-label"})
    world.tool(erin, "marker-session", "marker-tool")
    world.hook(erin, "marker-session", "marker-hook")
    world.tool(erin, "marker-tools-only", "marker-tool")
    world.hook(erin, "marker-hooks-only", "marker-hook")
    for kind, ref in (("session", "marker-session"), ("run", "marker-run")):
        assert erin.put(f"/api/labels/{kind}/{ref}", json={"name": "marker-name"}).status_code == 200
    asked = 0
    for route in world.client.app.routes:
        path = getattr(route, "path", "")
        if "GET" not in (getattr(route, "methods", None) or ()) or path in ("/", "/app", "/auth/login", "/openapi.json") or "full_path" in path:
            continue
        for session in ("marker-session", "marker-tools-only", "marker-hooks-only"):
            url = (path.replace("{session_id}", session).replace("{run_id}", "marker-run").replace("{action_id}", action))
            if "{" in url:
                continue
            for query in ("", "?q=marker&palette=1", "?q=marker", "?run_id=marker-run", "?session_id=marker-session",
                          "?q=o&run=marker", "?q=o&trace=marker", "?q=o&agent=marker"):
                answer = carol.get(url + query)
                asked += 1
                text = answer.text.replace(action if action in url else "\0", "")
                for value in {session, "marker-run", *([query] if query else [])}:
                    text = text.replace(value, "")          # what she asked for may be said back, nothing more
                assert "marker" not in text and "erin" not in text and action not in text, (url + query, answer.text[:400])
    assert asked > 300
    for name, arguments in (("list_sessions", {}), ("list_runs", {}), ("explain", {"action_id": action}),
                            ("get_session", {"session_id": "marker-session"}), ("search", {"query": "marker-text"}),
                            ("get_tool_calls", {"query": "marker-tool"}), ("get_tool_calls", {"session_id": "marker-session"}),
                            ("get_tool_calls", {"session_id": "marker-tools-only"}), ("get_run_status", {"run_id": "marker-run"})):
        said = mcp(carol, name, **arguments)
        for value in arguments.values():
            said = said.replace(value, "")
        assert "marker" not in said and "erin" not in said, (name, said[:300])


def test_another_persons_work_cannot_be_changed_or_replayed(world):
    carol, erin = world.person("carol"), world.person("erin")
    world.call(erin, "s-erin", "r-erin")
    for method, path, body in (("put", "/api/labels/session/s-erin", {"name": "x"}), ("put", "/api/labels/run/r-erin", {"name": "x"}),
                               ("post", "/api/runs/r-erin/stop", {}), ("post", "/api/runs/r-erin/end", {}),
                               ("delete", "/api/runs/r-erin/stop", None), ("delete", "/api/sessions/s-erin", None),
                               ("delete", "/api/sessions/s-erin/loop-block", None)):
        answer = carol.request(method, path, **({"json": body} if body is not None else {}))
        assert answer.status_code == 404, (path, answer.status_code, answer.text)
    assert len(erin.get("/session/s-erin").json()) == 1


def test_writing_in_another_persons_session_opens_nothing(world):
    carol, erin = world.person("carol"), world.person("erin")
    world.call(erin, "shared", "shared-run", "marker-text")
    world.hook(erin, "hooks", "marker-hook")
    world.tool(erin, "tools", "marker-tool")
    for name in ("shared", "hooks", "tools"):
        world.tool(carol, name, "mine")
        world.hook(carol, name, "Mine")
    world.call(carol, "hooks", "shared-run")
    world.call(carol, "tools")
    world.call(carol, "shared")
    for path in ("/api/sessions/{}/events", "/api/traces/{}/steps", "/api/sessions/{}/gateway-calls", "/session/{}", "/export/{}"):
        for name in ("shared", "hooks", "tools"):
            assert "marker" not in carol.get(path.format(name)).text, (path, name)
    assert {r["tool"] for r in carol.get("/api/gateway-calls?q=mail").json()} == {"mine"}
    assert "shared" not in ids(carol) and "shared-run" not in ids(carol, "runs")
    assert "marker" not in mcp(carol, "get_tool_calls", session_id="tools")


def test_two_people_with_the_same_tool_are_two_runs(world):
    carol, erin = world.person("carol"), world.person("erin")
    system = [{"role": "system", "content": "You are the same coding agent for everyone, with one long prompt."}]
    for who, session in ((carol, "c1"), (erin, "e1"), (carol, "c2"), (erin, "e2")):
        world.client.post("/v1/chat/completions", headers={"x-agenticledger-ingest-key": who.key,
                          "x-agenticledger-session-id": session},
                          json={"model": "gpt-4o", "messages": [*system, {"role": "user", "content": "hello"}]})
    runs = [{c["session_id"] for r in who.get("/api/runs").json()
             for c in who.get(f"/api/runs/{r['run_id']}/calls").json()} for who in (carol, erin)]
    assert runs == [{"c1", "c2"}, {"e1", "e2"}]


def test_projects_add_to_own_work_and_filing_takes_nothing_away(world):
    carol, frank = world.person("carol"), world.person("frank")
    world.call(carol, "s-carol", "r-carol")
    world.call(frank, "s-frank", "r-frank")
    world.tool(carol, "s-carol", "send-to-team")
    assert ids(frank) == {"s-frank"}
    assert carol.put("/api/labels/session/s-carol", json={"project": "x"}).status_code == 403
    assert world.alice.put("/api/labels/session/s-carol", json={"project": "x"}).status_code == 200
    assert ids(frank) == {"s-frank", "s-carol"} and ids(carol) == {"s-carol"}
    assert "send-to-team" in frank.get("/api/sessions/s-carol/gateway-calls").text
    assert carol.get("/session/s-carol").status_code == 200
    assert frank.get("/api/reports").json()["totals"]["call_count"] == 2
    # A filed session that two people wrote in shows each only what the project gives them.
    world.call(frank, "s-carol")
    assert ids(carol) == set() and carol.get("/session/s-carol").status_code == 404


def test_the_name_that_stands_for_own_work_cannot_be_a_project(world):
    carol = world.person("carol")
    own = "person:" + carol.who["person_id"]
    world.call(carol, "s-carol")
    for browser in (carol, world.alice):
        assert browser.post("/api/projects", json={"name": own}).status_code == 400
        assert browser.put("/api/labels/session/s-carol", json={"project": own}).status_code == 400
    assert world.alice.post("/api/projects", json={"name": "y"}).status_code == 201
    assert world.alice.put("/api/projects/y", json={"name": own}).status_code == 400


def test_a_replay_belongs_to_the_owner_of_the_original(proxy):
    world = World(proxy, replay_api_key="sk-replay")
    carol, erin = world.person("carol"), world.person("erin")
    action = world.call(carol, "s-carol")
    assert erin.post("/api/replay", json={"action_id": action}).status_code == 404
    done = world.alice.post("/api/replay", json={"action_id": action})
    assert done.status_code == 200, done.text
    copy, = carol.get("/session/replay-" + action[:8]).json()       # hers to see, whoever ran it again
    assert copy["person_id"] == carol.who["person_id"]
    assert erin.get("/session/replay-" + action[:8]).status_code == 404


def test_the_default_shows_members_what_it_always_did(proxy):
    world = World(proxy, members_see_own=False)
    carol, erin, frank = (world.person(name) for name in ("carol", "erin", "frank"))
    world.call(erin, "s-erin")
    world.call(frank, "s-frank")
    assert ids(carol) == {"s-erin", "s-frank"} and carol.get("/api/whoami").json()["projects"] is None
    assert ids(frank) == set()      # a scoped person sees their projects only, as before
