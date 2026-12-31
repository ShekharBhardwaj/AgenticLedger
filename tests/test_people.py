"""People own keys: whose call it was is decided by the key, never by what the caller writes,
and when a person leaves, everything of theirs ends."""
import json

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from agenticledger.idp import DEFAULT_CLIENT_ID, ROLE_MAP, LocalIdP
from agenticledger.proxy.oidc import OIDCConfig, parse_role_map

from .conftest import openai_response
from .test_oidc import ISSUER, sign_in

HERE = {"sec-fetch-site": "same-origin"}
AGENTS = {"preview_only": False, "servers": {"mail": {"url": "https://mail.example/mcp"}},
          "identities": {"helper": {"tools": ["mail/send"]}}}
CHAT = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hello"}]}


@pytest.fixture
def team(proxy):
    """A ledger with sign-in, and a browser for each person who signs in."""
    def start(**more):
        idp_app = LocalIdP(issuer=ISSUER).app()
        client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), **{
            "personal_keys": True, "agent_config": AGENTS, "oidc_config": OIDCConfig(
                issuer=ISSUER, client_id=DEFAULT_CLIENT_ID, role_map=parse_role_map(ROLE_MAP),
                public_url="http://testserver", provider_name="Test IdP"), **more})
        client.app.state.oidc.transport = httpx.ASGITransport(app=idp_app)

        def person(name):
            browser = TestClient(client.app, headers=HERE)
            done = sign_in(browser, TestClient(idp_app), name)
            return browser, done
        return client, person
    return start


def key(browser, **body):
    made = browser.post("/api/me/keys", json={"name": "Laptop", **body})
    assert made.status_code == 201, made.text
    return made.json()


def call(client, token, **headers):
    return client.post("/v1/chat/completions", json=CHAT, headers={
        "x-agenticledger-ingest-key": token, "authorization": "Bearer sk-test", **headers})


def record(browser, answer):
    found = browser.get("/api/calls/" + answer.headers["x-agenticledger-action-id"]).json()
    return found.get("call", found)


def test_the_key_says_who_called_whatever_the_caller_writes(team):
    client, person = team()
    alice, _ = person("alice")
    carol, _ = person("carol")
    hers = key(carol)["token"]
    plain = record(alice, call(client, hers))
    assert plain["user_id"] == "carol@example.test" and plain["person_id"] and plain["user_label"] is None
    assert plain["team"] is None
    lied = record(alice, call(client, hers, **{"x-agenticledger-user-id": "alice@example.test"}))
    assert lied["user_id"] == "carol@example.test" and lied["person_id"] == plain["person_id"]
    assert lied["user_label"] == "alice@example.test"


def test_a_key_that_belongs_to_nobody_works_as_before(team):
    client, person = team()
    alice, _ = person("alice")
    made = alice.post("/api/tokens", json={"name": "Support", "role": "ingest"}).json()
    row = record(alice, call(client, made["token"], **{"x-agenticledger-user-id": "customer-7"}))
    assert row["user_id"] == "customer-7" and row["person_id"] is None and row["team"] == "Support"


def test_a_team_key_can_belong_to_a_person(team):
    client, person = team()
    alice, _ = person("alice")
    carol, _ = person("carol")
    who = carol.get("/api/whoami").json()["person_id"]
    made = alice.post("/api/tokens", json={"name": "Support", "role": "ingest", "person_id": who}).json()
    row = record(alice, call(client, made["token"]))
    assert row["team"] == "Support" and row["user_id"] == "carol@example.test"
    assert [k["personal"] for k in carol.get("/api/me/keys").json()] == [False]
    assert alice.post("/api/tokens", json={"name": "x", "role": "ingest", "person_id": "nobody"}).status_code == 400
    assert alice.post("/api/tokens", json={"name": "x", "role": "viewer", "person_id": who}).status_code == 400


def test_what_a_personal_key_may_do_and_how_long(team):
    client, person = team()
    alice, _ = person("alice")
    carol, _ = person("carol")
    made = key(carol, days=1)
    listed, = carol.get("/api/me/keys").json()
    assert listed["name"] == "Laptop" and listed["personal"] and "token_hash" not in listed
    assert made["token"] not in json.dumps(alice.get("/api/tokens").json()) and "token_hash" not in alice.get("/api/tokens").text
    # It opens the relay and reads nothing.
    assert client.get("/api/sessions", headers={"authorization": "Bearer " + made["token"]}).status_code == 403
    for bad in ({"days": 91}, {"days": 0}, {"days": True}, {"name": ""}, {"name": "a\nb"}, {"role": "admin"}):
        assert carol.post("/api/me/keys", json={"name": "x", **bad}).status_code == 400, bad
    # Only the owner sees it here, and only the owner can end it here.
    assert alice.get("/api/me/keys").json() == []
    assert alice.delete("/api/me/keys/" + made["token_id"]).status_code == 404
    assert carol.delete("/api/me/keys/" + made["token_id"]).status_code == 200
    assert call(client, made["token"]).status_code == 403
    for _ in range(20):
        key(carol)
    assert carol.post("/api/me/keys", json={"name": "one more"}).status_code == 409


def test_making_keys_is_off_until_an_administrator_turns_it_on(team):
    client, person = team(personal_keys=False)
    carol, _ = person("carol")
    assert carol.post("/api/me/keys", json={"name": "Laptop"}).status_code == 404
    assert carol.get("/api/whoami").json()["personal_keys"] is False


def test_another_site_cannot_make_a_key(team):
    client, person = team()
    carol, _ = person("carol")
    assert carol.post("/api/me/keys", json={"name": "x"}, headers={"sec-fetch-site": "cross-site"}).status_code == 403


def test_when_a_person_leaves_everything_of_theirs_ends(team):
    client, person = team()
    alice, _ = person("alice")
    carol, _ = person("carol")
    who, me = (b.get("/api/whoami").json()["person_id"] for b in (carol, alice))
    hers = key(carol)["token"]
    team_key = alice.post("/api/tokens", json={"name": "Support", "role": "ingest", "person_id": who}).json()["token"]
    agent = alice.post("/api/agents/helper/credentials", json={"hours": 1, "person_id": who}).json()["token"]
    others = key(alice)["token"]
    assert client.get("/agents/me", headers={"authorization": "Bearer " + agent}).status_code == 200

    before = {row["id"]: row for row in alice.get("/api/people").json()}
    assert before[who]["active_keys"] == 3 and before[who]["removed_at"] is None and before[me]["active_keys"] == 1
    assert carol.post(f"/api/people/{me}/remove").status_code == 403
    assert alice.post(f"/api/people/{me}/remove").status_code == 409
    assert alice.post(f"/api/people/{who}/remove").json() == {"person_id": who, "signins_ended": 1, "keys_ended": 3}
    assert carol.get("/api/whoami").status_code == 401
    assert call(client, hers).status_code == call(client, team_key).status_code == 403
    assert client.get("/agents/me", headers={"authorization": "Bearer " + agent}).status_code == 403
    assert call(client, others).status_code == 200      # and nobody else's

    after = {row["id"]: row for row in alice.get("/api/people").json()}[who]
    assert after["removed_at"] and after["active_keys"] == after["active_signins"] == 0

    # The identity provider still knows her, and that is not enough.
    _, refused = person("carol")
    assert refused.status_code == 403 and "removed from this ledger" in refused.text
    assert alice.post("/api/agents/helper/credentials", json={"person_id": who}).status_code == 400

    assert alice.post(f"/api/people/{who}/restore").status_code == 200
    back, done = person("carol")
    assert done.status_code == 302 and back.get("/api/whoami").status_code == 200
    assert call(client, hers).status_code == 403        # an old key stays ended
    actions = [row["action"] for row in alice.get("/api/audit").json()]
    assert {"person_remove", "person_restore", "personal_key_issue", "auth_refused"} <= set(actions)


async def test_a_key_made_while_its_owner_is_removed_does_not_work(team):
    client, person = team()
    alice, _ = person("alice")
    carol, _ = person("carol")
    who = carol.get("/api/whoami").json()["person_id"]
    made = key(carol)
    alice.post(f"/api/people/{who}/remove")

    async def undo():       # as if the key had been written a moment after the removal
        store = client.app.state.store
        await store._db.execute("UPDATE api_tokens SET revoked_at = NULL WHERE token_id = ?", (made["token_id"],))
        await store._db.commit()
    if hasattr(client.app.state.store, "_db"):
        client.portal.call(undo)
        assert call(client, made["token"]).status_code == 403


def test_a_tool_call_carries_the_person_too(team, monkeypatch):
    client, person = team()
    alice, _ = person("alice")
    carol, _ = person("carol")
    who = carol.get("/api/whoami").json()["person_id"]
    card = alice.post("/api/agents/helper/credentials", json={"hours": 1, "person_id": who}).json()
    client.post("/agents/mcp/mail", headers={
        "authorization": "Bearer " + card["token"], "accept": "application/json, text/event-stream",
        "x-agenticledger-session-id": "s1", "x-agenticledger-user-id": "alice@example.test"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "wipe", "arguments": {}}})
    row, = alice.get("/api/sessions/s1/gateway-calls").json()
    assert row["outcome"] == "denied" and row["agent"] == "helper"
    assert row["user_id"] == "carol@example.test" and row["person_id"] == who and row["user_label"] == "alice@example.test"
    listed, = alice.get("/api/agents").json()["credentials"]
    assert listed["person"] == "carol@example.test"


def test_erasing_a_name_also_clears_it_from_other_peoples_calls(team):
    client, person = team()
    alice, _ = person("alice")
    carol, _ = person("carol")
    kept = call(client, key(carol)["token"], **{"x-agenticledger-user-id": "customer-7"})
    assert alice.delete("/api/users/customer-7").json()["deleted"] == 0
    assert record(alice, kept)["user_label"] is None


def test_telemetry_carries_the_person_too(team):
    client, person = team()
    alice, _ = person("alice")
    carol, _ = person("carol")
    span = {"traceId": "ab" * 16, "spanId": "cd" * 8, "name": "chat gpt-4o-mini", "startTimeUnixNano": "1700000000000000000",
            "endTimeUnixNano": "1700000001000000000", "attributes": [
                {"key": k, "value": {"stringValue": v}} for k, v in (
                    ("gen_ai.system", "openai"), ("gen_ai.operation.name", "chat"), ("gen_ai.request.model", "gpt-4o-mini"),
                    ("user.id", "alice@example.test"), ("session.id", "otel-1"))]}
    sent = client.post("/v1/traces", json={"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]},
                       headers={"x-agenticledger-ingest-key": key(carol)["token"]})
    assert sent.status_code == 200
    found = [c for s in alice.get("/api/sessions").json() for c in alice.get("/session/" + s["session_id"]).json()]
    assert [c["user_id"] for c in found] == ["carol@example.test"], found
