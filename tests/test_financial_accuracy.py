"""Cross-backend checks on amounts shown to the operator and admission races."""

import asyncio
import csv
import io

import httpx2 as httpx
import pytest

from agenticledger.proxy.app import _check_budgets
from agenticledger.proxy.export import build_export
from agenticledger.proxy.replay import finish_replay, replay_step
from agenticledger.proxy.reports import estimate_whatif
from agenticledger.proxy.reservations import Reservation, ReservationLedger

from .conftest import openai_response
from .test_budget_reservation import BODY, _estimate


def test_unknown_and_local_zero_survive_aggregation_and_export(proxy):
    client = proxy(handler=lambda _: httpx.Response(200, json={**openai_response(), "model": "unlisted-engine"}))
    headers = {"x-agenticledger-run-id": "job", "x-agenticledger-session-id": "trial",
               "x-agenticledger-iteration": "1", "x-agenticledger-agent-name": "worker"}
    assert client.post("/v1/chat/completions", headers=headers,
                       json={**BODY, "model": "unlisted-engine"}).status_code == 200
    client.put("/api/labels/run/job", json={"project": "demo"})
    client.post("/api/runs/job/stop")
    assert client.post("/v1/chat/completions", headers=headers, json=BODY).status_code >= 400
    unknown, refusal = client.get("/session/trial").json()
    assert unknown["cost_usd"] is None and unknown["pricing_evidence"]["source"] == "unpriced"
    assert refusal["cost_usd"] == 0 and refusal["pricing_evidence"]["source"] == "free"
    for path in ("sessions", "runs", "runs/job/iterations"):
        row = client.get("/api/" + path).json()[0]
        assert row["call_count"] == 2 and row["unpriced_calls"] == 1
    report = client.get("/api/reports").json()
    for row in [report["totals"], report["daily"][0], report["agents"][0], report["projects"][0]]:
        assert row["call_count"] == 2 and row["unpriced_calls"] == 1
    rows = csv.DictReader(io.StringIO(client.get("/api/reports.csv").text))
    assert {r["model_id"]: int(r["unpriced_calls"]) for r in rows} == {
        "unlisted-engine": 1, "gpt-4o": 0}
    assert build_export("trial", [refusal])["session"]["total_cost_usd"] == 0
    assert build_export("trial", [unknown])["session"]["total_cost_usd"] is None
    assert build_export("trial", [unknown, refusal])["session"]["unpriced_calls"] == 1


def test_no_usage_does_not_imply_zero_savings_or_equal_replay_costs():
    estimate = estimate_whatif([{"cost_usd": None}], "gpt-4o", "openai")
    assert estimate["calls"] == 0
    assert estimate["delta_usd"] is estimate["estimated_cost_usd"] is None
    step = replay_step({"action_id": "source", "cost_usd": 0},
                       {"action_id": "result", "cost_usd": None, "content": "done"})
    report = finish_replay({"steps": [step]})["report"]
    assert report["original_unpriced_calls"] == 0 and report["replay_unpriced_calls"] == 1


async def test_commit_while_another_budget_read_is_in_flight():
    """The SELECT precedes a commit but its result arrives after release."""
    ledger = ReservationLedger()
    old = Reservation(ledger, 1)
    ledger.take(old, ("daily", "*"))
    new = Reservation(ledger, 1)

    class Store:
        reads = 0

        async def get_period_cost(self, since):
            self.reads += 1
            if self.reads == 1:
                old.release()
                return 0
            return 1

    store = Store()
    refusal, _ = await _check_budgets(store, {}, None, None, 1, reservation=new)
    assert refusal and store.reads == 2
    assert ledger.empty() and not ledger._reading


@pytest.mark.parametrize("background", [False, True])
def test_concurrent_admission_at_32_workers(proxy, background):
    # Gate all paid responses until the remaining requests have actually
    # been refused. This also exercises the PostgreSQL pool with >10 readers.
    gate = asyncio.Event()

    async def upstream(request):
        await gate.wait()
        return httpx.Response(200, json=openai_response(prompt_tokens=64, completion_tokens=8))

    client = proxy(handler=upstream, budget_daily=_estimate() * 3, async_capture=background)
    app = client.app

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            tasks = [asyncio.create_task(c.post(
                "/v1/chat/completions", json=BODY, headers={"x-agenticledger-session-id": f"s{i}"}))
                for i in range(32)]
            try:
                async def wait_for_refusals():
                    while sum(t.done() for t in tasks) < 29:
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(wait_for_refusals(), timeout=15)
            finally:
                gate.set()
                results = await asyncio.gather(*tasks)
            assert [r.status_code for r in results].count(429) == 29
            assert [r.status_code for r in results].count(200) == 3

            async def wait_for_commit():
                while not app.state.reservations.empty():
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(wait_for_commit(), timeout=15)
            assert (await c.post("/v1/chat/completions", json=BODY)).status_code == 429

    client.portal.call(run)
    assert len(client.upstream.requests) == 3
    assert app.state.capture_persisted == 3 and not app.state.capture_dropped
