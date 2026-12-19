"""Reproducible load test behind the README's published numbers.

Two questions an adopter asks, answered with measurements, not adjectives:

1. Capture throughput: how many proxied calls per second can the ledger
   sustain end to end (HTTP in, upstream forwarded, response captured)?
   Measured through the real ASGI app with an in-process mock upstream, so
   the number isolates the ledger's own overhead from provider latency.

2. Scale: what happens at a million captured calls? Database size on disk,
   and the latency of the dashboard's hot endpoints at that size.

Run it yourself (SQLite by default; pass a Postgres DSN to measure that):

    python scripts/loadtest.py --calls 2000 --seed 1000000
    python scripts/loadtest.py --dsn postgresql://... --seed 1000000

Numbers vary with hardware; the README states the machine used.
"""

import argparse
import asyncio
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

import httpx2 as httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agenticledger.proxy.app import create_app  # noqa: E402
from agenticledger.proxy.normalize import (  # noqa: E402
    CanonicalRequest,
    CanonicalResponse,
)
from agenticledger.proxy.store import Store  # noqa: E402

UPSTREAM = "http://upstream.loadtest"


def _openai_response() -> dict:
    return {
        "id": "chatcmpl-load", "object": "chat.completion", "model": "gpt-4o",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 40,
                  "total_tokens": 160},
    }


async def measure_throughput(dsn: str, calls: int, concurrency: int, managed: bool = False) -> dict:
    """Proxied calls/sec through the real app with a mock upstream."""
    from agenticledger.proxy.auth import generate_token

    options = {}
    token, hashed = generate_token()
    if managed:
        options = dict(managed_gateway=dict(models={"gpt-4o": dict(provider="openai")},
                                            routes={"bench": dict(teams=["bench"], targets=["gpt-4o"])}),
                       managed_transport=httpx.MockTransport(lambda r: httpx.Response(
                           200, json={"data": []} if r.method == "GET" else _openai_response())))
    app = create_app(upstream_url=UPSTREAM, dsn=dsn, **options)
    endpoint = "/ai/v1/chat/completions" if managed else "/v1/chat/completions"
    payload = {"model": "bench" if managed else "gpt-4o",
               "messages": [{"role": "user", "content": "load test"}]}
    canned = _openai_response()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ledger.test"
    ) as client, app.router.lifespan_context(app):
        if managed:
            await app.state.store.create_token("load-" + hashed[:16], "bench", hashed, "ingest",
                                               time.time(), time.time() + 3600)
            client.headers["Authorization"] = "Bearer " + token
        await app.state.client.aclose()
        app.state.client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json=canned)),
            base_url=UPSTREAM,
        )
        # Warm up (schema, first-connection costs stay out of the number).
        (await client.post(endpoint, json=payload)).raise_for_status()

        latencies: list[float] = []
        pending = iter(range(calls))

        async def worker() -> None:
            for i in pending:
                t0 = time.perf_counter()
                r = await client.post(
                    endpoint, json=payload,
                    headers={"x-agenticledger-session-id": f"load-{i % 50}",
                             "x-agenticledger-run-id": f"load-run-{i % 25}"},
                )
                r.raise_for_status()
                latencies.append(time.perf_counter() - t0)

        t0 = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(min(calls, concurrency))))
        wall = time.perf_counter() - t0

    if app.state.capture_dropped or app.state.capture_persisted != calls + 1:
        raise RuntimeError(f"Expected {calls + 1} captures including warmup, "
                           f"persisted {app.state.capture_persisted}, "
                           f"dropped {app.state.capture_dropped}")
    latencies.sort()
    return {
        "calls": calls,
        "concurrency": concurrency,
        "wall_seconds": round(wall, 2),
        "calls_per_second": round(calls / wall, 1),
        "p50_ms": round(1000 * statistics.median(latencies), 2),
        "p95_ms": round(1000 * latencies[int(0.95 * len(latencies)) - 1], 2),
    }


async def measure_scale(dsn: str, seed: int, db_path: Path | None) -> dict:
    """Seed `seed` calls directly through the store, then time the
    dashboard's hot endpoints at that size."""
    store = await Store.connect(dsn)
    try:
        t0 = time.perf_counter()
        batch = 1000
        for start in range(0, seed, batch):
            await asyncio.gather(*(
            store.save(
                f"{start + i:032x}",
                CanonicalRequest(
                    messages=[{"role": "user", "content": f"call {start + i}"}],
                    model_id="gpt-4o", provider="openai",
                    timestamp=time.time() - (seed - start - i) * 7.8,  # ~90 days of history
                ),
                CanonicalResponse(
                    content="ok", tool_calls=None, stop_reason="stop",
                    tokens_in=120, tokens_out=40, latency_ms=850.0,
                    cost_usd=0.0006,
                ),
                session_id=f"scale-{(start + i) // 40}",
                agent_name="loadtest",
            )
            for i in range(min(batch, seed - start))
        ))
        seed_wall = time.perf_counter() - t0
    finally:
        await store.close()

    # Dashboard hot paths, through the real app against the seeded store.
    app = create_app(upstream_url=UPSTREAM, dsn=dsn)
    timings: dict[str, float] = {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ledger.test"
    ) as client, app.router.lifespan_context(app):
        for name, url in (
            ("list_sessions", "/api/sessions"),
            ("reports_30d", "/api/reports?days=30"),
            ("one_session", "/session/scale-0"),
        ):
            t = time.perf_counter()
            r = await client.get(url)
            r.raise_for_status()
            timings[name] = round(1000 * (time.perf_counter() - t), 1)

    out = {
        "seeded_calls": seed,
        "seed_calls_per_second": round(seed / seed_wall, 0),
        "endpoint_ms": timings,
    }
    if db_path is not None and db_path.exists():
        out["db_size_mb"] = round(db_path.stat().st_size / 1_048_576, 1)
    return out


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--managed", action="store_true", help="Benchmark managed chat with a virtual team key")
    ap.add_argument("--calls", type=int, default=2000)
    ap.add_argument("--concurrency", type=int, default=32)
    ap.add_argument("--seed", type=int, default=1_000_000)
    ap.add_argument("--dsn", default=None,
                    help="Postgres DSN; default is a temp SQLite file")
    args = ap.parse_args()

    if args.concurrency < 1 or args.calls < 1 or args.seed < 0:
        ap.error("calls and concurrency must be positive and seed non-negative")
    if args.managed and args.dsn:
        ap.error("Managed benchmarks create a temporary team key. Use the isolated SQLite backend.")
    if args.dsn:
        dsn, db_path = args.dsn, None
    else:
        tmp = Path(tempfile.mkdtemp(prefix="al-loadtest-")) / "loadtest.db"
        dsn, db_path = f"sqlite:///{tmp}", tmp

    print(f"backend: {dsn.split(':', 1)[0]}", file=sys.stderr)
    results = {"throughput": await measure_throughput(
        dsn, args.calls, args.concurrency, args.managed)}
    print(json.dumps(results["throughput"]), file=sys.stderr)
    if args.seed:
        results["scale"] = await measure_scale(dsn, args.seed, db_path)
        print(json.dumps(results["scale"]), file=sys.stderr)
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    os.environ.setdefault("AGENTICLEDGER_LOOP_ACTION", "off")
    raise SystemExit(asyncio.run(main()))
