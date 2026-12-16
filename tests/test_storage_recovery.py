"""Crash, recovery, retention and transport tests with only synthetic data."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import httpx2 as httpx
import pytest

from agenticledger.proxy.store import Store

from .conftest import openai_response
from .test_store import make_req, save_call
from .test_upgrade_safety import SQLITE_0_6_0_DDL

_CHAT = {"model": "gpt-4o", "messages": [{"role": "user", "content": "synthetic"}]}
_PATH = "/v1/chat/completions"


async def test_sqlite_abort_during_write_then_backup_and_restore(tmp_path):
    source, copy = tmp_path / "old.db", tmp_path / "backup.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute(SQLITE_0_6_0_DDL)
        db.execute("INSERT INTO llm_calls(action_id, session_id, timestamp, model_id, provider, "
                   "messages, content) VALUES ('kept', 'trace', 1, 'model', 'openai', '[]', 'ok')")
        db.commit()

    # Run a real migration, commit new history and exit with no cleanup
    # while a second transaction is incomplete.
    child = """
import asyncio, os, sys
from agenticledger.proxy.store import Store

async def main():
    store = await Store.connect(sys.argv[1])
    await store.set_label('session', 'trace', project='demo')
    await store.save_agent_events([dict(id='event', session_id='trace',
                                       event='SessionStart', timestamp=1)])
    await store._db.execute("DELETE FROM llm_calls WHERE action_id = 'kept'")
    assert store._db.in_transaction
    os._exit(73)

asyncio.run(main())
"""
    dsn = f"sqlite:///{source}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTICLEDGER_")}
    proc = subprocess.run([sys.executable, "-c", child, dsn],
                          env={**env, "HOME": str(tmp_path)}, timeout=30, check=False)
    assert proc.returncode == 73

    async def verify(path):
        store = await Store.connect(f"sqlite:///{path}")
        try:
            assert (await store.get("kept"))["content"] == "ok"
            assert (await store.get_labels("session"))["trace"]["project"] == "demo"
            assert len(await store.get_agent_events("trace")) == 1
            async with store._db.execute("PRAGMA integrity_check") as cur:
                assert (await cur.fetchone())[0] == "ok"
            await save_call(store, session_id="trace")
        finally:
            await store.close()

    await verify(source)
    with closing(sqlite3.connect(source)) as db, closing(sqlite3.connect(copy)) as backup:
        db.backup(backup)
        db.execute("DELETE FROM llm_calls")
        db.commit()
    await verify(copy)


async def test_retention_removes_expired_records_and_linked_tool_data(store):
    for action, timestamp in (("expired", 1), ("keep", 20)):
        await save_call(store, req=make_req(timestamp=timestamp), action_id=action, session_id="s")
    await store.save_agent_events([
        {"id": key, "event": "SessionStart", "session_id": "s", "timestamp": ts}
        for key, ts in (("expired", 1), ("keep", 20))
    ])
    await store.save_tool_executions([
        {"session_id": "s", "tool_call_id": key, "timestamp": ts,
         "arguments": {"test": key}, "issued_by_action_id": issuer, "resolved_by_action_id": end}
        for key, ts, issuer, end in (
            ("standalone", 1, None, None), ("recent", 20, None, None),
            ("spans-cutoff", 20, "expired", "keep"), ("missing-ts", None, "expired", None),
            ("old-end", 20, "keep", "expired"),
        )
    ])
    assert await store.purge_older_than(20) == 1
    assert [r["action_id"] for r in await store.get_session("s")] == ["keep"]
    assert [r["id"] for r in await store.get_agent_events("s")] == ["keep"]
    assert [r["tool_call_id"] for r in await store.get_tool_executions("s")] == ["recent"]
    assert await store.purge_older_than(20) == 0


async def test_retention_failure_does_not_commit_a_partial_purge():
    store = await Store.connect("sqlite:///:memory:")
    try:
        await save_call(store, req=make_req(timestamp=1), session_id="s", action_id="old")
        await store.save_tool_executions([{"session_id": "s", "timestamp": 1}])
        await store.save_agent_events([
            {"id": "old", "event": "SessionStart", "session_id": "s", "timestamp": 1}])
        await store._db.execute("""
            CREATE TRIGGER fail_retention BEFORE DELETE ON agent_events
            BEGIN SELECT RAISE(ABORT, 'simulated outage'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="simulated outage"):
            await store.purge_older_than(10)
        await save_call(store, action_id="new", session_id="other")
        assert await store.get("old") and await store.get("new")
        assert len(await store.get_tool_executions("s")) == len(await store.get_agent_events("s")) == 1
    finally:
        await store.close()


def test_temporary_database_lock_is_visible_then_capture_recovers(proxy, tmp_path):
    db = tmp_path / "test.db"
    client = proxy(dsn=f"sqlite:///{db}", loop_action="off",
                   handler=lambda _: httpx.Response(200, json=openai_response()))
    client.portal.call(client.app.state.store._db.execute, "PRAGMA busy_timeout = 25")
    with closing(sqlite3.connect(db)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        assert client.get("/health").status_code == 200
        assert client.get("/readyz").status_code == 503
        assert client.post(_PATH, json=_CHAT).status_code == 200
        lock.rollback()
    ready = client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["capture_dropped"] == 1
    response = client.post(_PATH, json=_CHAT)
    assert client.get("/explain/" + response.headers["x-agenticledger-action-id"]).is_success


@pytest.mark.parametrize("error", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError])
def test_provider_unavailable_then_recovered(proxy, error):
    def down(request):
        raise error("synthetic outage", request=request)

    client = proxy(handler=down)
    failed = client.post(_PATH, json=_CHAT)
    assert failed.status_code == 502 and "synthetic outage" not in failed.text
    action = failed.headers["x-agenticledger-action-id"]
    assert client.get(f"/explain/{action}").json()["status_code"] == 502
    client.upstream.set(lambda _: httpx.Response(200, json=openai_response()))
    recovered = client.post(_PATH, json=_CHAT)
    assert recovered.status_code == 200
    assert client.get("/readyz").json()["capture_dropped"] == 0


async def test_user_erasure_covers_replay_descendants_and_late_tools(store):
    # Historical replay copies have only the parent link and framework.
    await save_call(store, action_id="source", session_id="shared", user_id="a")
    await save_call(store, action_id="copy", framework="replay", parent_action_id="source")
    await save_call(store, action_id="nested", framework="replay", parent_action_id="copy")
    await save_call(store, action_id="other", session_id="shared", user_id="b",
                    parent_action_id="source")
    await save_call(store, action_id="independent", framework="replay",
                    user_id="b", parent_action_id="other")
    await store.save_tool_executions([
        {"session_id": "shared", "tool_call_id": "derived", "issued_by_action_id": "nested"},
        {"session_id": "shared", "tool_call_id": "keep", "issued_by_action_id": "other"},
    ])
    result = await store.delete_user_records("a")
    assert result["calls_deleted"] == 3 and result["tools_deleted"] == 1
    assert await store.get("other") and await store.get("independent")
    assert not await store.get("source") and not await store.get("nested")
    await store.save_tool_executions([
        {"session_id": "shared", "tool_call_id": "late", "issued_by_action_id": "source",
         "resolved_by_action_id": "other", "arguments": "erased input"}])
    assert [t["tool_call_id"] for t in await store.get_tool_executions("shared")] == ["keep"]


async def test_postgres_pool_recovers_from_interrupted_transaction(store):
    if not hasattr(store, "_pool"):
        pytest.skip("requires the disposable Postgres test store")
    await save_call(store, action_id="original", session_id="trace")
    async with store._pool.acquire() as conn:
        await conn.execute("BEGIN")
        await conn.execute("DELETE FROM llm_calls WHERE action_id = 'original'")
        # Simulate a lost client connection. Only this fixture's connection is closed.
        conn.terminate()
    await store.ping()
    assert await store.get("original")
    await save_call(store, action_id="after", session_id="trace")
    assert len(await store.get_session("trace")) == 2
