"""Time real history requests on synthetic calls. Use a disposable PG database.

Run once per size to isolate peak client RSS. Pass BENCHMARK_PG_DSN to use
Postgres (creates and drops a unique scratch schema). No provider is contacted.
"""

import argparse
import asyncio
import json
import os
import resource
import statistics
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2 as httpx
from loadtest import UPSTREAM, Store, create_app, measure_throughput


@asynccontextmanager
async def scratch():
    base = os.getenv("BENCHMARK_PG_DSN")
    if not base:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bench.db"
            yield f"sqlite:///{path}", path
        return
    import asyncpg
    schema = "bench_" + uuid.uuid4().hex
    async with asyncpg.create_pool(base, min_size=1, max_size=1) as pool:
        await pool.execute(f"CREATE SCHEMA {schema}")
        try:
            yield base + ("&" if "?" in base else "?") + f"search_path={schema}", None
        finally:
            await pool.execute(f"DROP SCHEMA {schema} CASCADE")


async def seed_data(dsn, count, pg):
    """Bulk-load outside the timed requests. 40 calls per session, 80 per run."""
    store = await Store.connect(dsn)
    await store.close()
    now = int(time.time())
    series = (f"generate_series(0,{count - 1}) AS series(i)" if pg else "series")
    prefix = "" if pg else (
        f"WITH RECURSIVE series(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM series WHERE i+1<{count})")
    ts = f"{now} - ({count}-1-i) * 7.8"
    if pg:
        ts = f"to_timestamp({ts})"
    messages = """('[{"role":"user","content":"call ' || i || '"}]')"""
    if pg:
        messages += "::jsonb"
    sql = f"""{prefix}
        INSERT INTO llm_calls(action_id, session_id, run_id, iteration, timestamp, model_id,
            provider, messages, content, agent_name, app_id, tokens_in, tokens_out,
            latency_ms, cost_usd, status_code, team)
        SELECT 'action-' || i, 's-' || (i/40), 'r-' || (i/80), i%8+1, {ts},
            CASE WHEN i%2=0 THEN 'gpt-4o' ELSE 'gpt-4o-mini' END,
            'openai', {messages}, CASE WHEN i=0 THEN 'earliest' ELSE 'ok' END,
            'agent-' || ((i/40)%10), 'app-' || ((i/80)%8), 120, 40, 500+i%700,
            0.0006, 200, 'team-' || ((i/80)%4)
        FROM {series}"""
    if pg:
        import asyncpg
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(sql)
            await conn.execute("ANALYZE llm_calls")
            return await conn.fetchval("SELECT pg_total_relation_size('llm_calls')")
        finally:
            await conn.close()
    import sqlite3
    conn = sqlite3.connect(dsn.removeprefix("sqlite:///"))
    try:
        conn.execute(sql)
        conn.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()


async def history(count, repeats):
    async with scratch() as (dsn, path):
        size = await seed_data(dsn, count, path is None)
        app = create_app(upstream_url=UPSTREAM, dsn=dsn)
        results = {"calls": count, "backend": dsn.split(":")[0],
                   "repeats": repeats, "mib": round((size or path.stat().st_size) / 2**20, 1)}
        timings = {}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://ledger.test"
        ) as client, app.router.lifespan_context(app):
            for name, url in (
                ("sessions", "/api/sessions"),
                ("runs", "/api/runs"),
                ("old_session", "/api/sessions?q=s-0"),
                ("old_run", "/api/runs?q=r-0"),
                ("session_detail", "/session/s-0"),
                ("run_detail", "/api/runs/r-0"),
                ("common_search", "/api/search?q=ok&model=gpt"),
                ("rare_search", "/api/search?q=earliest&agent=agent-0"),
                ("report", "/api/reports?days=30"),
            ):
                samples = []
                for _ in range(repeats + 1):
                    start = time.perf_counter()
                    response = await client.get(url)
                    samples.append(1000 * (time.perf_counter() - start))
                    response.raise_for_status()
                timings[name] = round(statistics.median(samples[1:]), 2)
                if "x-total-count" in response.headers:
                    results[name] = int(response.headers["x-total-count"])
                if name == "rare_search":
                    assert [r["action_id"] for r in response.json()] == ["action-0"]
                print(name, timings[name], file=sys.stderr, flush=True)
        results["median_ms"] = timings
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        results["peak_rss_mib"] = round(rss / (2**20 if sys.platform == "darwin" else 1024), 1)
        return results


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=10000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--calls", type=int, default=0, help="also time concurrent capture")
    args = parser.parse_args()
    if args.seed < 1 or args.repeats < 1 or args.calls < 0:
        parser.error("seed and repeats must be positive and calls non-negative")
    results = await history(args.seed, args.repeats)
    if args.calls:
        results["capture"] = []
        for concurrency in (1, 32):
            async with scratch() as (dsn, _):
                results["capture"].append(await measure_throughput(dsn, args.calls, concurrency))
    print(json.dumps(results))


if __name__ == "__main__":
    os.environ["AGENTICLEDGER_LOOP_ACTION"] = "off"
    asyncio.run(main())
