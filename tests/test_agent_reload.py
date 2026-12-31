"""New tool settings without a restart: looked at first, applied as one, and no call in flight fails."""
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx2 as httpx
import pytest

from agenticledger import config as settings_file

from . import test_agents
from .conftest import openai_response
from .test_agent_sessions import CONFIG as WEB_CONFIG
from .test_agent_sessions import WEB, Browser
from .test_agent_stdio import NOTES, SERVER, gone, text, use
from .test_agents import ADMIN, BASE, bearer, grant, rpc

settings = test_agents.settings
RELOAD = BASE + "/reload"


@pytest.fixture
def ledger(proxy, settings):
    def start(first):
        written = {"now": first}

        def source():
            if isinstance(written["now"], Exception):
                raise written["now"]
            return json.loads(json.dumps(written["now"]))
        client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()),
                       agent_config=source(), agent_source=source)
        return client, written
    return start


def apply(client):
    seen = client.post(RELOAD, headers=ADMIN, json={}).json()
    done = client.post(RELOAD, headers=ADMIN, json={"apply": seen["mark"]})
    assert done.status_code == 200 and done.json()["applied"] is True, done.text
    return done.json()["changes"]


def notes(*tools, agents=("ada",), **more):
    return {"servers": {"notes": {"command": [sys.executable, SERVER], **more}},
            "identities": {name: {"tools": ["notes/" + tool for tool in tools]} for name in agents}}


def test_look_first_then_apply_exactly_that(ledger):
    c, written = ledger(notes("note", "pid"))
    ada = grant(c, "ada")
    pid = text(use(c, ada, "pid"))
    written["now"] = notes("note", "pid", "env", agents=("ada", "bob"))
    seen = c.post(RELOAD, headers=ADMIN, json={}).json()
    assert seen["applied"] is False and seen["changes"] == {
        "servers": {}, "agents": {"added": ["bob"], "changed": ["ada"]}, "other": []}
    assert "error" in use(c, ada, "env").json()         # looking changes nothing
    written["now"] = notes("note", "pid", "env", "crash", agents=("ada", "bob"))
    assert c.post(RELOAD, headers=ADMIN, json={"apply": seen["mark"]}).status_code == 409
    assert "error" in use(c, ada, "env").json()
    apply(c)
    assert "result" in use(c, ada, "env").json() and "result" in use(c, grant(c, "bob"), "note", text="x").json()
    assert text(use(c, ada, "pid")) == pid              # an unchanged program keeps running
    actions = [(r["action"], r["details"]) for r in c.get("/api/audit", headers=ADMIN).json()]
    assert any(a == "agent_settings_apply" and "bob" in d for a, d in actions)


def test_a_mistake_changes_nothing(ledger):
    c, written = ledger(notes("note"))
    ada = grant(c, "ada")
    for wrong in ({"servers": {}, "identities": {"ada": {"tools": ["gone/x"]}}}, {"surprise": 1}, ValueError("Could not read x")):
        written["now"] = wrong
        answer = c.post(RELOAD, headers=ADMIN, json={})
        assert answer.status_code == 400 and answer.json()["detail"].startswith("Nothing was changed.")
        assert text(use(c, ada, "note", text="still here")).endswith("still here")


def test_only_an_administrator_may(ledger, proxy):
    c, _ = ledger(notes("note"))
    assert c.post(RELOAD, json={}).status_code == 401
    viewer = c.post("/api/tokens", headers=ADMIN, json={"name": "v", "role": "editor"}).json()["token"]
    assert c.post(RELOAD, headers={"authorization": "Bearer " + viewer}, json={}).status_code == 403
    assert c.post(RELOAD, headers=bearer(grant(c, "ada")), json={}).status_code in (401, 403)
    assert c.post(RELOAD, headers=ADMIN, json={"config": {}}).status_code == 400    # settings are never sent in


def test_what_was_taken_away_is_gone_at_once(ledger):
    c, written = ledger(notes("note", "pid", agents=("ada", "bob")))
    ada, bob = grant(c, "ada"), grant(c, "bob")
    pid = text(use(c, bob, "pid"))
    written["now"] = notes("note", agents=("ada",))
    apply(c)
    assert "error" in use(c, ada, "pid").json()
    assert use(c, bob, "note", text="x").status_code == 403
    written["now"] = {"identities": {"ada": {}}}
    apply(c)
    assert gone(pid) and use(c, ada, "note", text="x").status_code == 403


def test_calls_in_flight_finish_while_settings_change_again_and_again(ledger):
    c, written = ledger(notes("note", "slow", "pid"))
    ada = grant(c, "ada")
    stop, answers = threading.Event(), []

    def caller():
        while not stop.is_set():
            answers.append(use(c, ada, "note", text="x"))
    with ThreadPoolExecutor(5) as pool:
        running = [pool.submit(caller) for _ in range(4)]
        slow = pool.submit(use, c, ada, "slow", seconds=1)
        time.sleep(0.2)
        for n in range(12):
            # A different program every time, so each change replaces the one that is answering.
            written["now"] = notes("note", "slow", "pid", timeout_seconds=20 + n)
            assert apply(c)["servers"] == {"changed": ["notes"]}
            time.sleep(0.05)
        stop.set()
        for one in running:
            one.result()
        assert "result" in slow.result().json()
    assert len(answers) > 20
    assert [a.text for a in answers if a.status_code != 200 or "result" not in a.json()] == []
    assert {row["agent"] for row in c.app.state.agents.processes.rows()} <= {"ada"}


def test_an_open_session_ends_only_when_its_server_changed(ledger):
    c, written = ledger(WEB_CONFIG)
    c.app.state.agents.transport = httpx.MockTransport(Browser())
    surfer = grant(c, "surfer")

    def begin():
        return c.post(WEB, headers=bearer(surfer), json=rpc("initialize")).headers["mcp-session-id"]

    def read(session):
        return c.post(WEB, headers={**bearer(surfer), "mcp-session-id": session}, json=rpc(name="read", arguments={}))
    session = begin()
    assert read(session).status_code == 200
    written["now"] = {**WEB_CONFIG, "sessions_per_agent": 1}
    assert apply(c)["other"] == ["sessions_per_agent"]
    assert read(session).status_code == 200
    assert c.post(WEB, headers=bearer(surfer), json=rpc("initialize")).status_code == 429
    servers = {**WEB_CONFIG["servers"], "browser": {**WEB_CONFIG["servers"]["browser"], "session_minutes": 5}}
    written["now"] = {**WEB_CONFIG, "servers": servers}
    apply(c)
    assert read(session).status_code == 404 and read(begin()).status_code == 200
    assert any(r["action"] == "agent_session_close" and "reason=settings" in r["details"]
               for r in c.get("/api/audit", headers=ADMIN).json())


def test_the_rules_file_is_read_again(ledger, tmp_path):
    pytest.importorskip("cedarpy")
    entitled = {"servers": {"mail": {"url": "https://mail.invalid/mcp"}}, "identities": {"lyra": {}}}
    rules = tmp_path / "rules.cedar"
    rules.write_text('@id("none") forbid(principal, action, resource);')
    c, _ = ledger(dict(entitled, policy_file=str(rules)))
    before = c.get(BASE, headers=ADMIN).json()["policy"]["rules"]
    rules.write_text('@id("all") permit(principal, action, resource);')
    assert apply(c)["other"] == ["policy_file"]
    after = c.get(BASE, headers=ADMIN).json()["policy"]["rules"]
    assert [r["id"] for r in before] == ["none"] and [r["id"] for r in after] == ["all"]


def test_the_file_is_the_source_unless_the_environment_decides(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[agents]\npreview_only = true\n')
    monkeypatch.setattr(settings_file, "loaded_path", path)
    monkeypatch.setattr(settings_file, "applied_from_file", {"AGENTICLEDGER_AGENTS"})
    monkeypatch.setenv("AGENTICLEDGER_AGENTS", '{"preview_only": false}')
    assert json.loads(settings_file.agent_settings()) == {"preview_only": True}
    path.write_text("[agents\n")
    with pytest.raises(ValueError, match="Could not read"):
        settings_file.agent_settings()
    monkeypatch.setattr(settings_file, "applied_from_file", set())
    assert json.loads(settings_file.agent_settings()) == {"preview_only": False}


def test_without_a_source_it_says_so(proxy, settings):
    c = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), agent_config=notes("note"))
    assert c.post(RELOAD, headers=ADMIN, json={}).status_code == 409
    assert c.get(BASE, headers=ADMIN).json()["can_reload"] is False
    assert NOTES.endswith("notes")
