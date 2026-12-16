"""Cross-trace replay with a pinned evaluation version and an explicit cost review."""
import asyncio
import json
import threading

import httpx2 as httpx
import pytest

from .conftest import UPSTREAM_URL, openai_response
from .test_batch_replay import _wait_job

PREVIEW = "/api/replay/preview"
BATCH = "/api/replay/batch"
JOBS = "/api/replay/jobs"


def _seed(client):
    cases = []
    for i in range(3):
        response = client.post("/v1/chat/completions", headers={"x-agenticledger-session-id": f"trace-{i}"},
                               json={"model": "gpt-4o", "messages": [{"role": "user", "content": str(i)}]})
        cases.append({"action_id": response.headers["x-agenticledger-action-id"],
                      "checks": {"contains": "correct"}, "verify": i != 1})
    cases.reverse()
    cases.append({"input": "private question", "checks": {"exact": "answer"}, "verify": True})
    created = client.post("/api/datasets", json={"name": "Desk", "cases": cases,
                                                 "thresholds": {"min_success_pct": 100, "min_steps": 2}})
    assert created.is_success, created.text
    return created.json()


def _client(proxy):
    return proxy(handler=lambda r: httpx.Response(200, json=openai_response("correct")),
                 replay_api_key="synthetic")


def _review(client, pin):
    params = dict(pin, model="gpt-4o-mini", provider="openai")
    preview = client.get(PREVIEW, params=params)
    assert preview.is_success, preview.text
    info = preview.json()
    assert info["total"] == 4 and info["eligible"] == 2 and sum(info["skipped"].values()) == 2
    assert info["estimated_cost_usd"] > 0 and info["selection"] and not info["blocked"]
    assert "private question" not in preview.text
    return dict(params, selection=info["selection"])


def test_cross_trace_replay_grades_original_version_and_never_resends(proxy):
    client = _client(proxy)
    pin = _seed(client)
    payload = _review(client, pin)
    url = "/api/datasets/" + pin["dataset_id"]
    revision = client.get(url).json()
    revision["thresholds"] = {"min_steps": 100}
    assert client.put(url, json=revision).is_success
    assert len(client.upstream.requests) == 3
    client.upstream.set(lambda r: httpx.Response(200, json=openai_response("correct", model="gpt-4o-mini")))
    started = client.post(BATCH, json=payload)
    assert started.status_code == 202, started.text
    job_id = started.json()["job_id"]
    job = _wait_job(client, job_id)
    assert job["scope"] == "dataset" and job["dataset_version"] == 1
    assert job["total"] == job["report"]["replayed"] == 2
    assert job["evaluation"]["thresholds"]["status"] == "pass"
    assert job["evaluation"]["recommendation"] == "trial"
    assert [json.loads(r.content)["messages"][0]["content"] for r in client.upstream.requests[3:]] == ["2", "0"]
    query = {"scope": "dataset", "ref_id": pin["dataset_id"]}
    assert client.get(JOBS, params=dict(query, version=2)).json()["jobs"] == []
    assert client.get(JOBS, params=dict(query, version=1)).json()["jobs"][0]["job_id"] == job_id
    client.app.state.replay_jobs.clear()
    assert _wait_job(client, job_id)["evaluation"] == job["evaluation"]
    evaluate = f"{JOBS}/{job_id}/evaluate"
    assert client.post(evaluate, json=pin).json() == job["evaluation"]
    assert client.post(evaluate, json=dict(pin, version=2)).status_code == 400
    assert client.post(BATCH, json=payload).status_code == 409
    assert len(client.upstream.requests) == 5
    assert client.delete("/api/sessions/trace-0").is_success
    partial = _wait_job(client, job_id)
    assert partial["initial_total"] == 2 and partial["total"] == 1
    assert "evaluation" not in partial and "expired" in partial["evaluation_error"]
    assert client.get(PREVIEW, params=pin).json()["blocked"]
    assert client.delete(url + "?version=2").is_success
    assert client.get(f"{JOBS}/{job_id}").status_code == 404
    assert client.get(JOBS, params=query).json()["jobs"] == []


def test_confirmation_binds_target_version_and_eligibility(proxy):
    client = _client(proxy)
    pin = _seed(client)
    payload = _review(client, pin)
    for patch in ({"selection": None}, {"model": "another-model"}, {"provider": "anthropic"}):
        assert client.post(BATCH, json={**payload, **patch}).status_code == 409
    for patch in ({"version": None}, {"version": True}, {"session_id": "trace-2"}, {"run_id": "x"}):
        assert client.post(BATCH, json={**payload, **patch}).status_code == 400
    assert client.get(PREVIEW, params={"dataset_id": pin["dataset_id"]}).status_code == 400
    assert client.get(PREVIEW, params=dict(pin, version=42)).status_code == 404
    assert client.get(PREVIEW, params=dict(pin, run_id="x")).status_code == 400
    assert client.post("/api/stop").is_success
    assert client.delete("/api/stop").is_success
    assert client.post(BATCH, json=payload).status_code == 409
    assert client.get(JOBS).json()["jobs"] == [] and len(client.upstream.requests) == 3


def test_no_eligible_cases_without_review_or_recorded_inputs(proxy):
    client = _client(proxy)
    pin = client.post("/api/datasets", json={"name": "Standalone", "cases": [{"input": "question"}]}).json()
    info = client.get(PREVIEW, params=dict(pin, model="gpt-4o-mini")).json()
    assert info["eligible"] == 0 and info["blocked"] and info["selection"] is None
    assert client.post(BATCH, json=dict(pin, model="gpt-4o-mini")).status_code == 409
    assert not client.upstream.requests


@pytest.mark.parametrize("failure_count", [1, 2])
def test_provider_errors_are_counted_and_not_retried(proxy, failure_count):
    client = _client(proxy)
    payload = _review(client, _seed(client))

    def respond(request):
        if len(client.upstream.requests) <= 3 + failure_count:
            return httpx.Response(503, text="sensitive details")
        return httpx.Response(200, json=openai_response("correct", model="gpt-4o-mini"))

    client.upstream.set(respond)
    job = _wait_job(client, client.post(BATCH, json=payload).json()["job_id"])
    assert len(client.upstream.requests) == 5 and job["report"]["failed"] == failure_count
    assert "sensitive details" not in json.dumps(job)
    if failure_count == 1:
        assert job["evaluation"]["recommendation"] == "insufficient"
    else:
        assert "evaluation" not in job and job["evaluation_error"]


@pytest.mark.parametrize("stop", ["cancel", "global", "delete"])
def test_cancel_stops_queued_calls_and_keeps_completed_results(proxy, stop):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response("correct")),
                   replay_targets={"openai": {"url": UPSTREAM_URL, "key": "test"}})
    pin = _seed(client)
    first, release = threading.Event(), threading.Event()
    sent = []

    async def respond(request):
        sent.append(request)
        first.set()
        await asyncio.to_thread(release.wait, 5)
        return httpx.Response(200, json=openai_response("correct", model="gpt-4o-mini"))

    client.app.state.replay_clients["openai"] = httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url=UPSTREAM_URL)
    job_id = client.post(BATCH, json=_review(client, pin)).json()["job_id"]
    url = f"{JOBS}/{job_id}"
    try:
        assert first.wait(5)
        assert client.get(url).json()["status"] == "running"
        if stop == "cancel":
            assert client.post(url + "/cancel").is_success
            assert client.get(url).json()["cancel_requested"]
        elif stop == "global":
            assert client.post("/api/stop").is_success
            assert client.delete("/api/stop").is_success
        else:
            assert client.delete("/api/datasets/" + pin["dataset_id"] + "?version=1").is_success
    finally:
        release.set()
    if stop == "delete":
        async def finish():
            await asyncio.gather(*client.app.state.replay_tasks)
        client.portal.call(finish)
        assert client.get(url).status_code == 404
    else:
        job = _wait_job(client, job_id)
        assert job["report"]["replayed"] == job["report"]["cancelled"] == 1
        assert job["evaluation"]["recommendation"] == "insufficient"
        assert client.post(url + "/cancel").status_code == 404
    assert len(sent) == 1


def test_cost_confirmation_expires_and_is_tied_to_editor(proxy, monkeypatch):
    from agenticledger.proxy.bulk_replay import Reviews

    reviews = Reviews()
    key = ("editor", "dataset")
    token = reviews.issue(key)
    reviews.pending[token] = (0, key)
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="Review"):
        reviews.consume(token, key)

    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = _client(proxy)
    client.headers["x-agenticledger-api-key"] = "master-key"
    pin = _seed(client)
    payload = _review(client, pin)
    for role in ("editor", "viewer"):
        auth = client.post("/api/tokens", json={"role": role, "name": role}).json()
        headers = {"x-agenticledger-api-key": auth["token"]}
        expected = 403 if role == "viewer" else 409
        assert client.post(BATCH, headers=headers, json=payload).status_code == expected
        if role == "viewer":
            info = client.get(PREVIEW, params=dict(pin, model="gpt-4o-mini"), headers=headers).json()
            assert info["blocked"] and info["selection"] is None
            assert client.post(JOBS + "/absent/cancel", headers=headers).status_code == 403
    assert len(client.upstream.requests) == 3


def test_reopen_dataset_report_in_new_proxy_without_provider(proxy, tmp_path):
    dsn = "sqlite:///" + str(tmp_path / "bulk.db")
    first = proxy(handler=lambda r: httpx.Response(200, json=openai_response("correct")),
                  dsn=dsn, replay_api_key="synthetic")
    pin = _seed(first)
    job_id = first.post(BATCH, json=_review(first, pin)).json()["job_id"]
    original = _wait_job(first, job_id)
    second = proxy(dsn=dsn)
    reopened = _wait_job(second, job_id)
    assert reopened["evaluation"] == original["evaluation"]
    assert reopened["dataset_version"] == pin["version"] and reopened["rebuilt"]
    assert reopened["steps"][0]["source_session_id"] == "trace-2"
    assert not second.upstream.requests
