"""Tool servers the gateway starts itself: isolated for each agent, given no secrets, and replaced when they fail."""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx2 as httpx
import pytest

from agenticledger.proxy import agent_sessions
from agenticledger.proxy.agents import AgentGateway

from . import test_agents
from .conftest import openai_response
from .test_agents import ADMIN, BASE, bearer, grant, rpc

settings = test_agents.settings
SERVER = str(Path(__file__).with_name("stdio_server.py"))
NOTES = "/agents/mcp/notes"
TOOLS = ["note", "pid", "env", "slow", "crash", "strict"]


def config(**more):
    return {"servers": {"notes": {"command": [sys.executable, SERVER], **more}},
            "identities": {name: {"tools": ["notes/" + tool for tool in TOOLS]} for name in ("ada", "bob")}}


@pytest.fixture
def notes(proxy, settings, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-the-ledgers-own")
    monkeypatch.setenv("AGENTICLEDGER_AGENT_SECRET_NOTES", "for-notes-only")
    return lambda **more: proxy(handler=lambda r: httpx.Response(200, json=openai_response()),
                                agent_config=config(**more))


def use(client, card, tool, session=None, **arguments):
    headers = {**bearer(card), **({"mcp-session-id": session} if session else {})}
    return client.post(NOTES, headers=headers, json=rpc(name=tool, arguments=arguments))


def text(reply):
    assert reply.status_code == 200, reply.text
    return reply.json()["result"]["content"][0]["text"]


def gone(pid, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False



def test_a_program_is_a_tool_server_and_each_agent_has_its_own(notes):
    c = notes()
    ada, bob = grant(c, "ada"), grant(c, "bob")
    listed = c.post(NOTES, headers=bearer(ada), json=rpc("tools/list")).json()["result"]["tools"]
    assert [tool["name"] for tool in listed] == TOOLS   # not secret_tool, which nobody was granted
    assert text(use(c, ada, "note", text="ada was here")) == "ada was here"
    # Warm between calls, and nothing one agent left behind reaches another.
    assert text(use(c, ada, "note", text="again")) == "ada was here | again"
    assert text(use(c, bob, "note", text="hello")) == "hello"
    assert text(use(c, ada, "pid")) == text(use(c, ada, "pid")) != text(use(c, bob, "pid"))
    row = c.get(BASE, headers=ADMIN).json()["servers"][0]
    assert row["transport"] == "command" and SERVER not in json.dumps(row)


def test_a_program_gets_its_own_settings_and_none_of_the_ledgers(notes, tmp_path):
    c = notes(env={"NOTES_KEY": "$AGENTICLEDGER_AGENT_SECRET_NOTES", "MODE": "plain"}, cwd=str(tmp_path))
    seen = json.loads(text(use(c, grant(c, "ada"), "env")))
    assert seen["NOTES_KEY"] == "for-notes-only" and seen["MODE"] == "plain" and seen["PATH"]
    assert "sk-the-ledgers-own" not in seen.values() and "master-key" not in seen.values()
    assert not [name for name in seen if name.startswith("AGENTICLEDGER")]


def test_a_crash_is_reported_at_once_and_the_next_call_gets_a_new_process(notes):
    c = notes(timeout_seconds=30)
    card = grant(c, "ada")
    before, started = text(use(c, card, "pid")), time.monotonic()
    assert use(c, card, "crash").status_code == 502
    assert time.monotonic() - started < 5
    assert text(use(c, card, "pid")) != before


def test_calls_run_side_by_side_and_a_slow_one_hits_its_limit_alone(notes):
    c = notes(timeout_seconds=1)
    card = grant(c, "ada")
    before = text(use(c, card, "pid"))
    with ThreadPoolExecutor(4) as pool:
        slow = pool.submit(use, c, card, "slow", seconds=3)
        quick = [pool.submit(use, c, card, "slow", seconds=0.2) for _ in range(3)]
        assert [text(q.result()) for q in quick] == ["slept 0.2"] * 3
        assert slow.result().status_code == 502
    assert text(use(c, card, "pid")) == before


def test_refused_arguments_come_back_with_the_servers_reason(notes):
    c = notes()
    reply = use(c, grant(c, "ada"), "strict")
    assert reply.status_code == 200
    assert reply.json()["error"] == {"code": -32602, "message": "city is required"}
    actions = [row["action"] for row in c.get("/api/audit", headers=ADMIN).json()]
    assert "agent_tool_error" in actions and "agent_delivery_failed" not in actions


def test_a_kept_session_owns_its_process_and_ends_with_it(notes):
    c = notes(sessions=True)
    card = grant(c, "ada")
    first, second = (c.post(NOTES, headers=bearer(card), json=rpc("initialize")).headers["mcp-session-id"]
                     for _ in range(2))
    assert text(use(c, card, "note", first, text="one")) == "one"
    assert text(use(c, card, "note", second, text="two")) == "two"
    pid = text(use(c, card, "pid", first))
    assert c.delete(NOTES, headers={**bearer(card), "mcp-session-id": first}).status_code == 204
    assert gone(pid)
    # A crash loses what the session held, so the agent is told to start a new one.
    assert use(c, card, "crash", second).status_code == 502
    assert use(c, card, "note", second, text="three").status_code == 404


def test_a_program_that_cannot_start_and_the_kill_switch(notes):
    c = notes(command=[sys.executable, SERVER, "broken"])
    assert use(c, grant(c, "ada"), "pid").status_code == 502
    c = notes(command=["/no/such/program"])
    assert use(c, grant(c, "ada"), "pid").status_code == 502
    c = notes()
    card = grant(c, "ada")
    text(use(c, card, "pid"))
    c.app.state.calls_stopped = True
    assert use(c, card, "pid").status_code == 403


def test_nothing_outlives_the_ledger(notes):
    c = notes()
    pid = text(use(c, grant(c, "ada"), "pid"))
    c.__exit__(None, None, None)
    assert gone(pid)


def test_a_busy_session_does_not_outlive_the_ledger_either(notes, monkeypatch):
    monkeypatch.setattr(agent_sessions, "PATIENCE", 0.2)
    c = notes(sessions=True)
    card = grant(c, "ada")
    held = c.post(NOTES, headers=bearer(card), json=rpc("initialize")).headers["mcp-session-id"]
    pid = text(use(c, card, "pid", held))
    session, = c.app.state.agents.sessions.open.values()
    c.portal.call(session.lock.acquire)     # a call that does not come back
    c.__exit__(None, None, None)
    assert gone(pid)


@pytest.mark.parametrize("server", [
    {"command": "npx server"}, {"command": []}, {"command": ["x", ""]}, {"command": ["x"], "url": "https://x.invalid"},
    {"command": ["x"], "key_env": "AGENTICLEDGER_AGENT_SECRET_SHOP"}, {"command": ["x"], "cwd": "relative"},
    {"command": ["x"], "env": {"A": "$OPENAI_API_KEY"}}, {"command": ["x"], "env": {"A": 1}},
    {"command": ["x"], "env": {"A": "$AGENTICLEDGER_AGENT_SECRET_UNSET"}}, {"command": ["x"], "timeout_seconds": 0},
])
def test_a_command_entry_is_checked_when_the_ledger_starts(settings, server):
    with pytest.raises(ValueError):
        AgentGateway({"servers": {"notes": server}}, True, True)
