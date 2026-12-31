"""A tool client connects by its person signing in: to their own computer only, seen and allowed by them, ended at once."""
import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from . import test_agents
from .conftest import openai_response
from .test_agent_reload import apply
from .test_agent_stdio import SERVER
from .test_agents import ADMIN, bearer, grant, rpc
from .test_joining import HERE, browser, invite, link

settings = test_agents.settings
BACK = "http://localhost:50123/callback"
PROOF = "v" * 50
BASE = "http://testserver"


def config(**people):
    import sys
    return {"servers": {"notes": {"command": [sys.executable, SERVER]}},
            "identities": {name: {"tools": ["notes/note"], "people": who} for name, who in people.items()}}


@pytest.fixture
def ledger(proxy, settings):
    def start(**people):
        written = {"now": config(**people)}
        c = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), personal_keys=True,
                  agent_config=written["now"], agent_source=lambda: json.loads(json.dumps(written["now"])))
        return c, written
    return start


def joined(client, name="Dana"):
    who = browser(client)
    assert who.post("/auth/join/accept", json=link(invite(client, ADMIN, who=name))).status_code == 200
    return who


def registered(program, **more):
    return program.post("/oauth/register", json={"client_name": "Claude Code", "redirect_uris": [BACK], **more})


def request_for(client_id, **more):
    asked = {"response_type": "code", "client_id": client_id, "redirect_uri": BACK, "state": "st", "resource": BASE + "/agents/mcp",
             "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(PROOF.encode()).digest()).rstrip(b"=").decode(),
             "code_challenge_method": "S256", **more}
    return {k: v for k, v in asked.items() if v is not None}


def allow(person, asked, answer="allow", **more):
    page = person.get("/oauth/authorize", params=asked)
    assert page.status_code == 200, page.text
    ticket = re.search(r'name="ticket" value="([^"]+)"', page.text)[1]
    agent = re.search(r'name="agent" value="([^"]+)"', page.text)[1]
    done = person.post("/oauth/authorize", data={"ticket": ticket, "agent": agent, "answer": answer, **more}, follow_redirects=False)
    return page, done


def answered(done):
    assert done.status_code == 303 and done.headers["location"].startswith(BACK + "?"), done.text
    return {k: v[0] for k, v in parse_qs(urlsplit(done.headers["location"]).query).items()}


def swap(program, known_as, code, **more):
    fields = {"grant_type": "authorization_code", "code": code, "redirect_uri": BACK, "client_id": known_as,
              "code_verifier": PROOF, "resource": BASE + "/agents/mcp", **more}
    return program.post("/oauth/token", data=fields)


def connect(client, person, **more):
    program = TestClient(client.app)
    client_id = registered(program).json()["client_id"]
    code = answered(allow(person, request_for(client_id), **more)[1])["code"]
    given = swap(program, client_id, code)
    assert given.status_code == 200, given.text
    return program, {"token": given.json()["access_token"]}


def use(program, card):
    return program.post("/agents/mcp", headers=bearer(card), json=rpc(name="notes__note", arguments={"text": "hi"}))


def test_the_whole_way_from_a_refusal_to_a_tool_call(ledger):
    c, _ = ledger(helper=["*"])
    dana, program = joined(c), TestClient(c.app)
    refused = program.post("/agents/mcp", json=rpc("initialize"))
    where = re.search(r'resource_metadata="([^"]+)"', refused.headers["www-authenticate"])[1]
    assert refused.status_code == 401 and where == BASE + "/.well-known/oauth-protected-resource/agents/mcp"
    resource = program.get(where).json()
    assert resource["resource"] == BASE + "/agents/mcp"
    server = program.get(resource["authorization_servers"][0] + "/.well-known/oauth-authorization-server").json()
    assert server["code_challenge_methods_supported"] == ["S256"] and server["issuer"] == BASE
    client_id = registered(program).json()["client_id"]
    page, done = allow(dana, request_for(client_id))
    assert "Claude Code" in page.text and "Dana" in page.text and page.headers["x-frame-options"] == "DENY"
    answer = answered(done)
    assert answer["state"] == "st" and answer["iss"] == BASE
    given = swap(program, client_id, answer["code"])
    assert given.headers["cache-control"] == "no-store" and given.json()["token_type"] == "Bearer"
    card = {"token": given.json()["access_token"]}
    assert "hi" in use(program, card).text
    # In her name, listed with her keys, and she can end it.
    recorded = c.portal.call(c.app.state.store._dataset_read, "SELECT user_id, agent FROM gateway_tool_calls", [])
    assert recorded == [{"user_id": "Dana", "agent": "helper"}] or recorded[0]["user_id"] == "Dana"
    mine = dana.get("/api/me/keys").json()
    assert [(k["name"], k["program"]) for k in mine] == [("helper", "Claude Code")]
    assert dana.delete("/api/me/keys/" + mine[0]["token_id"]).status_code == 200
    ended = use(program, card)
    assert ended.status_code == 401 and "invalid_token" in ended.headers["www-authenticate"]


def test_a_code_works_once_for_the_program_that_asked(ledger):
    c, _ = ledger(helper=["dana"])
    dana, program = joined(c), TestClient(c.app)
    client_id = registered(program).json()["client_id"]
    other = registered(program, client_name="Other").json()["client_id"]

    def code():
        return answered(allow(dana, request_for(client_id))[1])["code"]
    for wrong in ({"code_verifier": "w" * 50}, {"redirect_uri": "http://localhost:1/callback"}, {"client_id": other},
                  {"resource": "https://elsewhere.example"}, {"grant_type": "password"}):
        assert swap(program, client_id, code(), **wrong).status_code == 400
    good = code()
    assert swap(program, client_id, good, code_verifier="w" * 50).status_code == 400
    assert swap(program, client_id, good).status_code == 400        # a wrong try uses it up
    good = code()
    assert [swap(program, client_id, good).status_code for _ in range(2)] == [200, 400]


@pytest.mark.parametrize("place", [
    "https://evil.example/callback", "http://evil.example/callback", "http://localhost.evil.example/", "http://localhost@evil.example/",
    "http://127.0.0.1.evil.example/", "http://localhost\\@evil.example/", "javascript:alert(1)", "http://localhost:99999999/", "http://10.0.0.5/",
    "http://localhost:1/#x", "", 7])
def test_an_answer_never_leaves_this_computer(ledger, place):
    c, _ = ledger(helper=["*"])
    dana, program = joined(c), TestClient(c.app)
    assert registered(program, redirect_uris=[place]).status_code == 400
    forged = base64.urlsafe_b64encode(json.dumps({"n": "x", "r": [place]}).encode()).rstrip(b"=").decode()
    good = registered(program).json()["client_id"]
    for client_id in (forged, good, "", "%%%"):
        page = dana.get("/oauth/authorize", params=request_for(client_id, redirect_uri=str(place)), follow_redirects=False)
        assert page.status_code == 400 and "location" not in page.headers


def test_a_port_may_differ_and_nothing_else(ledger):
    c, _ = ledger(helper=["*"])
    dana, program = joined(c), TestClient(c.app)
    client_id = registered(program).json()["client_id"]
    for place, status in (("http://localhost:61000/callback", 200), ("http://localhost:61000/other", 400), ("http://127.0.0.1:50123/callback", 400)):
        assert dana.get("/oauth/authorize", params=request_for(client_id, redirect_uri=place)).status_code == status
    for wrong in ({"code_challenge": None}, {"code_challenge_method": "plain"}, {"response_type": "token"}, {"resource": "https://x.example"}):
        sent = dana.get("/oauth/authorize", params=request_for(client_id, **wrong), follow_redirects=False)
        assert sent.status_code == 302 and "error=" in sent.headers["location"] and "code=" not in sent.headers["location"]


def test_only_the_person_can_allow_it(ledger):
    c, _ = ledger(helper=["*"])
    dana, sam, program = joined(c), joined(c, "Sam"), TestClient(c.app)
    client_id = registered(program, client_name="<script>x</script>").json()["client_id"]
    page = dana.get("/oauth/authorize", params=request_for(client_id))
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text
    ticket = re.search(r'name="ticket" value="([^"]+)"', page.text)[1]
    data = {"ticket": ticket, "agent": "helper", "answer": "allow"}
    hostile = TestClient(c.app, headers={"origin": "https://evil.example", "sec-fetch-site": "cross-site"}, cookies=dict(dana.cookies))
    assert hostile.post("/oauth/authorize", data=data).status_code == 403
    assert sam.post("/oauth/authorize", data=data).status_code == 400
    assert answered(allow(dana, request_for(client_id), answer="deny")[1])["error"] == "access_denied"
    assert answered(allow(dana, request_for(client_id), agent="boss")[1])["error"] == "access_denied"
    stranger = TestClient(c.app, headers=HERE).get("/oauth/authorize", params=request_for(client_id))
    assert stranger.status_code == 401 and "Sign in first" in stranger.text
    # The administrator's key is not a person.
    assert TestClient(c.app, headers={**HERE, **ADMIN}).get("/oauth/authorize", params=request_for(client_id)).status_code == 401


def test_who_may_connect_and_when_that_ends(ledger):
    c, written = ledger(helper=["DANA"], boss=["sam"])
    dana, sam, erin = joined(c), joined(c, "Sam"), joined(c, "Erin")
    client_id = registered(TestClient(c.app)).json()["client_id"]
    assert erin.get("/oauth/authorize", params=request_for(client_id)).status_code == 403
    assert 'value="boss"' not in dana.get("/oauth/authorize", params=request_for(client_id)).text
    (one, hers), (two, his) = connect(c, dana), connect(c, sam)
    issued = grant(c, "helper")
    assert use(one, hers).status_code == use(two, his).status_code == 200
    written["now"] = config(helper=[], boss=["sam"])
    apply(c)
    assert use(one, hers).status_code == 401 and use(two, his).status_code == 200
    assert use(one, issued).status_code == 200      # one an administrator issued does not depend on the list
    people = {p["name"]: p["id"] for p in c.get("/api/people", headers=ADMIN).json()}
    c.post(f"/api/people/{people['Sam']}/remove", headers=ADMIN)
    assert use(two, his).status_code == 401


def test_a_company_group_can_be_named(ledger):
    c, _ = ledger(helper=["group:Platform"])
    dana = joined(c)
    client_id = registered(TestClient(c.app)).json()["client_id"]
    assert dana.get("/oauth/authorize", params=request_for(client_id)).status_code == 403
    c.portal.call(c.app.state.store._change, "UPDATE people SET groups=? WHERE name=?", ['["platform"]', "Dana"])
    program, card = connect(c, dana)
    assert use(program, card).status_code == 200
    c.portal.call(c.app.state.store._change, "UPDATE people SET groups=? WHERE name=?", ["[]", "Dana"])
    assert use(program, card).status_code == 401


def test_off_unless_someone_is_named(ledger):
    c, _ = ledger(helper=[])
    refused = c.post("/agents/mcp", json=rpc("initialize"))
    assert refused.status_code == 401 and "www-authenticate" not in refused.headers
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server", "/oauth/authorize"):
        assert c.get(path).status_code == 404
    assert c.post("/oauth/register", json={}).status_code == c.post("/oauth/token", data={}).status_code == 404
