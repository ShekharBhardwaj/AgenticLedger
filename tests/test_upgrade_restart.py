"""Upgrade a populated v0.16.0 ledger, then boot a fresh proxy on it again.

Keep the fixture independent of the installed Store so the same checks run
against a wheel outside a Git checkout. All provider traffic is synthetic.
"""

import asyncio
import json
import logging
import os
import runpy
import sqlite3
import uuid
from contextlib import closing
from functools import partial

import httpx2 as httpx
import pytest
import uvicorn
from starlette.testclient import TestClient

from agenticledger import config

from .conftest import openai_response
from .test_batch_replay import _wait_job
from .test_upgrade_safety import PG_DSN

# Frozen call, marker and label tables from v0.16.0 (c422157), including the
# ALTER TABLE columns as they stand after startup. That release recorded
# replay calls with a parent link, before the replay_steps table existed.
_V016 = """
CREATE TABLE llm_calls (
    action_id TEXT PRIMARY KEY, session_id TEXT, timestamp {timestamp} NOT NULL,
    model_id TEXT NOT NULL, provider TEXT NOT NULL, messages {json} NOT NULL,
    tools {json}, content TEXT, tool_calls {json}, stop_reason TEXT,
    tokens_in INTEGER, tokens_out INTEGER, latency_ms {latency},
    user_id TEXT, agent_name TEXT, app_id TEXT, parent_action_id TEXT,
    environment TEXT, system_prompt TEXT, temperature {real}, max_tokens INTEGER,
    tool_results {json}, cost_usd {real}, handoff_from TEXT, handoff_to TEXT,
    status_code INTEGER, error_detail TEXT, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
    thinking TEXT, framework TEXT, thread_id TEXT, step_index INTEGER, turn_index INTEGER,
    prev_action_id TEXT, run_id TEXT, iteration INTEGER, loop_flags TEXT, team TEXT
);
CREATE TABLE labels (
    scope TEXT NOT NULL, ref_id TEXT NOT NULL, name TEXT, pinned {pin},
    project TEXT, icon TEXT, color TEXT, updated_at {real} NOT NULL, budget_usd {real},
    PRIMARY KEY (scope, ref_id)
);
CREATE TABLE run_markers (
    run_id TEXT PRIMARY KEY, ended_at {real} NOT NULL
);
INSERT INTO run_markers VALUES ('archived-job', 1750000012);
INSERT INTO labels (scope, ref_id, name, pinned, project, updated_at, budget_usd)
    VALUES ('run', 'archived-job', 'Nightly review', TRUE, 'history', 1750000000, 3.75);
INSERT INTO llm_calls (action_id, session_id, timestamp, model_id, provider, messages,
                       content, tokens_in, tokens_out, cost_usd, status_code, run_id,
                       iteration, parent_action_id, framework)
VALUES ('original', 'trace-before', {ts}, 'gpt-4o', 'openai',
        '[{{"role":"user","content":"original prompt"}}]', 'old answer',
        1000, 100, 0.0035, 200, 'archived-job', 1, NULL, 'worker'),
       ('old-replay', 'replay-run-archived', {ts}, 'gpt-4o-mini', 'openai',
        '[{{"role":"user","content":"original prompt"}}]', 'old replay answer',
        1000, 100, 0.00021, 200, NULL, NULL, 'original', 'replay');
"""


@pytest.fixture(params=[
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.skipif(
        not PG_DSN, reason="set AGENTICLEDGER_TEST_PG_DSN or AGENTICLEDGER_TEST_FULL_PG_DSN")),
])
def existing_ledger(request, tmp_path):
    if request.param == "sqlite":
        db = tmp_path / "existing.db"
        with closing(sqlite3.connect(db)) as conn:
            conn.executescript(_V016.format(timestamp="REAL", json="TEXT", real="REAL",
                                            pin="INTEGER DEFAULT 0", latency="INTEGER", ts="1750000000"))
        yield f"sqlite:///{db}"
        return

    import asyncpg

    # Keep the upgrade fixture separate from the suite's public tables.
    schema = f"upgrade_{uuid.uuid4().hex}"

    async def execute(sql):
        conn = await asyncpg.connect(PG_DSN)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    ddl = _V016.format(timestamp="TIMESTAMPTZ", json="JSONB", real="DOUBLE PRECISION",
                       pin="BOOLEAN DEFAULT FALSE", latency="DOUBLE PRECISION",
                       ts="to_timestamp(1750000000)")
    asyncio.run(execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}; {ddl}"))
    try:
        yield PG_DSN + ("&" if "?" in PG_DSN else "?") + f"search_path={schema}"
    finally:
        asyncio.run(execute(f"DROP SCHEMA {schema} CASCADE"))


def test_upgrade_and_restart_preserve_configuration_history_and_replay(existing_ledger, tmp_path,
                                                                     monkeypatch):
    settings = tmp_path / "agenticledger.toml"
    contents = f"""# Existing installation
[proxy]
db = {json.dumps(existing_ledger)}
upstream_url = "https://mock.test"
[budgets]
daily = 25
session = 8
[replay]
openai_url = "https://mock.test"
openai_key = "synthetic"
""".encode()
    settings.write_bytes(contents)
    env = {k: v for k, v in os.environ.items() if not k.lstrip("_").startswith("AGENTICLEDGER_")}
    env.update(HOME=str(tmp_path), AGENTICLEDGER_CONFIG=str(settings), AGENTICLEDGER_BUDGET_SESSION="6")
    requests = []

    def reply(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=openai_response("new replay answer"))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(reply)))
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(logging.getLogger("uvicorn.access"), "filters", [])

    def boot(environment):
        # Exercise the installed entry point, replacing only the network listener.
        monkeypatch.setattr(os, "environ", environment)
        monkeypatch.setattr(config, "applied_from_file", set())
        monkeypatch.setattr(config, "loaded_path", None)
        monkeypatch.setattr(config, "load_attempted", False)
        return TestClient(runpy.run_module("agenticledger.proxy.__main__")["app"])

    def verify(client):
        assert client.get("/readyz").is_success
        assert settings.read_bytes() == contents
        rows = {r["env"]: r for r in client.get("/api/settings").json()["rows"]}
        assert rows["AGENTICLEDGER_DSN"]["source"] == "file"
        for key, source, amount in (("DAILY", "file", 25), ("SESSION", "env", 6)):
            row = rows[f"AGENTICLEDGER_BUDGET_{key}"]
            assert row["source"] == source and float(row["value"]) == amount
        run = client.get("/api/runs/archived-job").json()
        assert run["label"] == "Nightly review" and run["pinned"]
        assert run["project"] == "history" and run["budget_usd"] == 3.75
        assert run["call_count"] == 1 and run["total_cost_usd"] == pytest.approx(0.0035)
        # Old runs also show as ended after the inactivity timeout. Verify
        # the original explicit end time survived, independently of status.
        markers = client.portal.call(client.app.state.store.get_run_end_markers, ["archived-job"])
        assert markers == {"archived-job": 1750000012}
        original, = client.get("/session/trace-before").json()
        assert original["action_id"] == "original" and original["content"] == "old answer"
        assert original["messages"] == [{"role": "user", "content": "original prompt"}]
        legacy = client.get("/api/replay/jobs/db:replay-run-archived").json()
        assert legacy["ref_id"] == "archived-job" and legacy["report"]["replayed"] == 1
        assert legacy["steps"][0]["replay_content"] == "old replay answer"

    with boot(env) as client:
        verify(client)
        result = client.post("/api/replay/batch", json={"session_id": "trace-before", "model": "gpt-4o"})
        assert result.status_code == 202
        job_id = result.json()["job_id"]
        live = _wait_job(client, job_id)
        assert live["report"]["replayed"] == 1

    with boot(config.restart_environment()) as restarted:
        verify(restarted)
        restored = restarted.get(f"/api/replay/jobs/{job_id}").json()
        assert restored["rebuilt"] and restored["report"] == live["report"]
        assert restored["steps"][0]["replay_action_id"] == live["steps"][0]["replay_action_id"]
        assert restored["steps"][0]["replay_content"] == "new replay answer"
    assert len(requests) == 1
    assert requests[0]["messages"] == [{"role": "user", "content": "original prompt"}]
    assert settings.read_bytes() == contents
