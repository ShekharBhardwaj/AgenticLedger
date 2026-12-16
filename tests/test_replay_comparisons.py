"""One reviewed submission, independent jobs, comparable measurements."""
import asyncio
import json
import threading

import httpx2 as httpx
import pytest

from .conftest import UPSTREAM_URL, openai_response
from .test_batch_replay import _wait_job
from .test_dataset_replay import JOBS, _client, _review, _seed

COMPARE = "/api/replay/compare"
PREVIEW = COMPARE + "/preview"
RESULTS = COMPARE + "/results"
FAST, BALANCED, LARGER = "gpt-4.1-nano", "gpt-4o-mini", "gpt-4.1-mini"


def _preview(client, pin, *models):
    data = dict(pin, candidates=[dict(model=model, provider="openai") for model in models])
    response = client.post(PREVIEW, json=data)
    assert response.is_success, response.text
    return response.json()


def _run(client, review):
    started = client.post(COMPARE, json=review)
    assert started.status_code == 202, started.text
    comparison = started.json()
    ids = [j["job_id"] for j in comparison["jobs"]]
    for job_id in ids:
        assert _wait_job(client, job_id)["comparison_id"] == comparison["comparison_id"]
    return dict(dataset_id=review["dataset_id"], version=review["version"], job_ids=ids)


def test_cheapest_passing_trial_wins_and_reopens_without_model_access(proxy, tmp_path):
    dsn = "sqlite:///" + str(tmp_path / "compare.db")
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response("correct")),
                   dsn=dsn, replay_api_key="synthetic")
    pin = _seed(client)
    review = _preview(client, pin, FAST, BALANCED, LARGER)
    assert review["eligible"] == 2 and review["total"] == 4 and review["requests"] == 6
    assert review["estimated_cost_usd"] == pytest.approx(sum(c["estimated_cost_usd"] for c in review["candidates"]))
    assert len(client.upstream.requests) == 3

    def respond(request):
        model = json.loads(request.content)["model"]
        return httpx.Response(200, json=openai_response("wrong" if model == FAST else "correct", model=model))

    client.upstream.set(respond)
    query = _run(client, review)
    assert client.post(COMPARE, json=review).status_code == 409
    assert len(client.upstream.requests) == 9
    reopened = proxy(dsn=dsn)
    jobs = reopened.get(JOBS, params=dict(scope="dataset", ref_id=pin["dataset_id"], version=1)).json()["jobs"]
    assert len(jobs) == 3 and len({j["comparison_id"] for j in jobs}) == 1 and jobs[0]["comparison_id"]
    response = reopened.post(RESULTS, json=query)
    assert response.is_success, response.text
    results = response.json()
    assert results["original"]["passed"] == 2
    assert results["best_job_ids"] == [query["job_ids"][1]]
    first, second, third = [r["metrics"] for r in results["candidates"]]
    assert first["thresholds"] == "fail" and first["regressions"] == 2
    assert second["cost_usd"] < third["cost_usd"] and second["passed"] == 2
    assert "action_id" not in response.text and not reopened.upstream.requests


def test_invalid_comparison_never_dispatches_even_the_first_model(proxy):
    client = _client(proxy)
    pin = _seed(client)
    review = _preview(client, pin, FAST, BALANCED)
    candidates = review["candidates"]
    for values in ([], [candidates[0]], candidates * 3, [None, {}],
                   [candidates[0], {"model": FAST}], [candidates[0], {"model": " "}]):
        assert client.post(PREVIEW, json=dict(pin, candidates=values)).status_code == 400
    for patch in (dict(selection=None), dict(candidates=candidates[::-1]),
                  dict(selection=_review(client, pin)["selection"]),
                  dict(candidates=[candidates[0], {"model": BALANCED, "provider": "anthropic"}])):
        assert client.post(COMPARE, json={**review, **patch}).status_code == 409
    assert client.post("/api/stop").is_success
    assert client.delete("/api/stop").is_success
    assert client.post(COMPARE, json=review).status_code == 409
    assert len(client.upstream.requests) == 3 and not client.get(JOBS).json()["jobs"]


def test_failed_partial_and_unpriced_models_cannot_win(proxy):
    client = _client(proxy)
    pin = _seed(client)
    review = _preview(client, pin, FAST, BALANCED, "unpriced-model")
    assert review["estimated_cost_usd"] is None

    def respond(request):
        body = json.loads(request.content)
        model = body["model"]
        if model == FAST or (model == BALANCED and body["messages"][0]["content"] == "0"):
            return httpx.Response(503, text="private provider detail")
        return httpx.Response(200, json=openai_response("correct", model=model))

    client.upstream.set(respond)
    query = _run(client, review)
    results = client.post(RESULTS, json=query).json()
    assert results["best_job_ids"] == []
    a, b, c = results["candidates"]
    assert a["completed"] == 0 and b["completed"] == 1 and a["metrics"] is b["metrics"] is None
    assert c["metrics"]["cost_usd"] is None and c["metrics"]["recommendation"] == "insufficient"
    assert "private provider detail" not in json.dumps(results)


def test_comparison_requires_one_authorized_dataset_version(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = _client(proxy)
    client.headers["x-agenticledger-api-key"] = "master-key"
    pin = _seed(client)
    viewer = {"x-agenticledger-api-key": client.post("/api/tokens", json={"role": "viewer", "name": "v"}).json()["token"]}
    review = _preview(client, pin, FAST, BALANCED)
    for url in (PREVIEW, COMPARE):
        assert client.post(url, headers=viewer, json=review).status_code == 403
    query = _run(client, review)
    assert client.post(RESULTS, headers=viewer, json=query).is_success
    for patch in (dict(version=True), dict(version=2), dict(dataset_id="other"), dict(job_ids=["a", "a"])):
        assert client.post(RESULTS, json={**query, **patch}).status_code == 400
    revision = client.get("/api/datasets/" + pin["dataset_id"]).json()
    assert client.put("/api/datasets/" + pin["dataset_id"], json=revision).is_success
    other = _run(client, _preview(client, dict(pin, version=2), FAST, BALANCED))
    mixed = [query["job_ids"][0], other["job_ids"][1]]
    assert client.post(RESULTS, json=dict(query, job_ids=mixed)).status_code == 400
    assert client.delete("/api/datasets/" + pin["dataset_id"] + "?version=2").is_success
    assert client.post(RESULTS, json=query).status_code == 404


def test_cancel_one_candidate_does_not_interrupt_others(proxy):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response("correct")),
                   replay_targets={"openai": {"url": UPSTREAM_URL, "key": "test"}})
    pin = _seed(client)
    started, release = threading.Event(), threading.Event()
    sent = []

    async def respond(request):
        model = json.loads(request.content)["model"]
        sent.append(model)
        if model == FAST:
            started.set()
            await asyncio.to_thread(release.wait, 8)
        return httpx.Response(200, json=openai_response("correct", model=model))

    client.app.state.replay_clients["openai"] = httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url=UPSTREAM_URL)
    response = client.post(COMPARE, json=_preview(client, pin, FAST, BALANCED))
    a, b = [j["job_id"] for j in response.json()["jobs"]]
    query = dict(pin, job_ids=[a, b])
    try:
        assert started.wait(5)
        assert _wait_job(client, b)["report"]["replayed"] == 2
        live = client.post(RESULTS, json=query).json()
        assert [r["status"] for r in live["candidates"]] == ["running", "waiting"]
        assert not live["best_job_ids"]
        row, = client.get("/api/replay/opportunities").json()["datasets"]
        assert row["status"] == "running" and row["savings_usd"] is None and not row["best_job_ids"]
        assert client.post(f"{JOBS}/{a}/cancel").is_success
    finally:
        release.set()
    assert _wait_job(client, a)["report"]["cancelled"] == 1
    results = client.post(RESULTS, json=query).json()
    assert results["best_job_ids"] == [b]
    assert results["candidates"][0]["metrics"] is None
    assert sent.count(FAST) == 1 and sent.count(BALANCED) == 2


def test_equal_cost_trials_share_the_recommendation(proxy):
    client = _client(proxy)
    pin = _seed(client)

    def respond(request):
        model = json.loads(request.content)["model"]
        units = 3 if model == FAST else 2
        return httpx.Response(200, json=openai_response("correct", model=model,
                                                       prompt_tokens=100 * units, completion_tokens=10 * units))

    client.upstream.set(respond)
    query = _run(client, _preview(client, pin, FAST, BALANCED))
    results = client.post(RESULTS, json=query).json()
    assert results["best_job_ids"] == query["job_ids"]
    row, = client.get("/api/replay/opportunities").json()["datasets"]
    assert set(row["best_job_ids"]) == set(query["job_ids"])
    assert row["savings_usd"] == results["candidates"][0]["metrics"]["savings_usd"]
    assert client.delete("/api/sessions/trace-0").is_success
    partial = client.post(RESULTS, json=query).json()
    assert not partial["best_job_ids"] and all(r["metrics"] is None for r in partial["candidates"])
