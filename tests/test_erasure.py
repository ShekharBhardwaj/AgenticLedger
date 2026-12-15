"""Erasure covers linked data while preserving unrelated sessions and users."""

import sqlite3
import time

import httpx2 as httpx
import pytest

from agenticledger.proxy.store import Store

from .conftest import openai_response, openai_tool_call
from .test_store import save_call


def test_erase_user_removes_captured_tool_arguments(proxy):
    tool = openai_tool_call(name="lookup", arguments='{"item":"example"}')
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response(tool_calls=[tool])))
    headers = {"x-agenticledger-user-id": "user-a", "x-agenticledger-session-id": "s"}
    user = {"role": "user", "content": "look up an item"}
    history = [user, {"role": "assistant", "content": None, "tool_calls": [tool]},
               {"role": "tool", "tool_call_id": "call_1", "content": "done"}]
    for messages in ([user], history):
        assert client.post("/v1/chat/completions", headers=headers, json={
            "model": "gpt-4o", "messages": messages,
        }).is_success
    assert len(client.get("/api/sessions/s/tools").json()) == 1
    result = client.delete("/api/users/user-a").json()
    assert result["deleted"] == 2 and result["tools_deleted"] == 1
    assert client.get("/session/s").status_code == 404
    assert client.get("/api/sessions/s/tools").json() == []


async def test_erase_user_checks_both_action_links_in_shared_sessions(store):
    for user in ("a", "b"):
        await save_call(store, action_id=user, session_id="shared", user_id=user)
    await store.save_tool_executions([
        {"session_id": "shared", "tool_call_id": first + last, "timestamp": time.time(),
         "issued_by_action_id": first, "resolved_by_action_id": last}
        for first, last in (("a", "b"), ("b", "a"), ("b", "b"))
    ])
    assert await store.delete_user("a") == 1
    assert [r["action_id"] for r in await store.get_session("shared")] == ["b"]
    assert [r["tool_call_id"] for r in await store.get_tool_executions("shared")] == ["bb"]


async def test_failed_sqlite_erase_preserves_tools_and_pending_capture():
    store = await Store.connect("sqlite:///:memory:")
    try:
        await save_call(store, action_id="first", session_id="s", user_id="a")
        await store.save_tool_executions([{"session_id": "s", "issued_by_action_id": "first"}])
        await store._db.execute("""
            CREATE TRIGGER fail_erase BEFORE DELETE ON llm_calls
            BEGIN SELECT RAISE(ABORT, 'synthetic error'); END
        """)
        await store._db.execute("""
            INSERT INTO llm_calls(action_id, session_id, timestamp, model_id, provider, messages)
            VALUES ('pending', 'other', 1, 'test', 'openai', '[]')
        """)
        with pytest.raises(sqlite3.IntegrityError, match="synthetic error"):
            await store.delete_user("a")
        assert store._db.in_transaction  # the capture still owns its commit
        await store._db.commit()
        assert await store.get("first") and await store.get("pending")
        assert len(await store.get_tool_executions("s")) == 1
    finally:
        await store.close()


def test_project_and_session_deletion_cover_event_only_traces(proxy):
    client = proxy()
    for sid in ("purge", "direct"):
        hook = {"session_id": sid, "hook_event_name": "SessionStart", "source": "startup"}
        assert client.post("/v1/hooks/claude-code", json=hook).is_success
    assert client.put("/api/labels/session/purge", json={"project": "demo"}).is_success
    assert len(client.get("/api/sessions?project=demo").json()) == 1
    purge = client.delete("/api/projects/demo?purge=true").json()
    assert purge["sessions_deleted"] == purge["events_deleted"] == 1
    assert purge["calls_deleted"] == purge["tools_deleted"] == 0
    assert client.get("/api/sessions/purge/events").json() == []
    assert len(client.get("/api/sessions/direct/events").json()) == 1
    deleted = client.delete("/api/sessions/direct")
    assert deleted.status_code == 200 and deleted.json()["events_deleted"] == 1
    assert client.delete("/api/sessions/direct").status_code == 404


def test_project_purge_has_no_history_limit(proxy):
    client = proxy()
    store = client.app.state.store

    async def seed():
        # One bulk statement on either backend. The earliest session must
        # be found even when 10,000 newer sessions belong to other projects.
        sqlite = hasattr(store, "_db")
        ts = "n" if sqlite else "to_timestamp(n)"
        sql = f"""
            WITH RECURSIVE ids(n) AS (
                SELECT 1 UNION ALL SELECT n+1 FROM ids WHERE n < 10002
            )
            INSERT INTO llm_calls(action_id, session_id, app_id, timestamp, model_id, provider, messages)
            SELECT 'a-' || n, 's-' || n, 'worker', {ts}, 'test', 'openai', '[]' FROM ids
        """
        if sqlite:
            await store._db.execute(sql)
            await store._db.commit()
        else:
            await store._pool.execute(sql)
        await store.save_tool_executions([{"session_id": "s-1", "issued_by_action_id": "a-1"}])

    client.portal.call(seed)
    assert client.post("/api/projects", json={"name": "bulk", "app_id": "worker"}).is_success
    assert client.put("/api/labels/session/s-2", json={"project": "keep"}).is_success
    result = client.delete("/api/projects/bulk?purge=true").json()
    assert result["sessions_deleted"] == result["calls_deleted"] == 10001
    assert result["tools_deleted"] == 1
    assert client.get("/session/s-1").status_code == 404
    assert client.get("/session/s-10002").status_code == 404
    assert client.get("/session/s-2").is_success
