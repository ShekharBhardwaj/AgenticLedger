"""Current, project-visible replay evidence only. Never dispatch while ranking."""
import json

import httpx2 as httpx
import pytest

from .conftest import openai_response
from .test_batch_replay import _wait_job
from .test_dataset_replay import BATCH, _client, _review, _seed
from .test_replay_comparisons import BALANCED, FAST, LARGER, _preview, _run

URL = "/api/replay/opportunities"


def _respond(request):
    model = json.loads(request.content)["model"]
    return httpx.Response(200, json=openai_response("wrong" if model == FAST else "correct", model=model))


def _rows(client):
    count = len(client.upstream.requests)
    response = client.get(URL)
    assert response.is_success, response.text
    assert len(client.upstream.requests) == count
    assert response.headers["cache-control"] == "no-store"
    for private in ("private question", "correct", "action_id", "messages", "verified_by", "content"):
        assert private not in response.text
    return response.json()["datasets"]


def test_rank_complete_passing_models_only(proxy):
    client = _client(proxy)
    assert _rows(client) == []
    pin = _seed(client)
    assert _rows(client)[0]["status"] == "unavailable"
    client.upstream.set(_respond)
    query = _run(client, _preview(client, pin, FAST, BALANCED, LARGER, "unpriced-model"))
    row, = _rows(client)
    assert row["best_job_ids"] == [query["job_ids"][1]]
    assert row["status"] == "trial" and row["cases"] == 2 and row["original_count"] == 4
    assert row["source_models"] == ["openai / gpt-4o"]
    candidates = {c["model"]: c["metrics"] for c in row["candidates"]}
    assert candidates[FAST]["cost_usd"] < candidates[BALANCED]["cost_usd"]
    assert candidates[FAST]["passed"] == 0 and candidates[FAST]["cost_per_pass_usd"] is None
    assert candidates["unpriced-model"]["cost_usd"] is None
    before, after = row["original"]["cost_usd"], candidates[BALANCED]["cost_usd"]
    assert candidates[BALANCED]["cost_per_pass_usd"] == after / 2
    assert row["savings_usd"] == pytest.approx(before - after)
    assert row["savings_pct"] == pytest.approx(100 * (1 - after / before))


def test_latest_failure_supersedes_success_and_revision_resets_evidence(proxy):
    client = _client(proxy)
    pin = _seed(client)
    client.upstream.set(_respond)
    _run(client, _preview(client, pin, FAST, BALANCED))
    assert _rows(client)[0]["status"] == "trial"
    client.upstream.set(lambda r: httpx.Response(503))
    job = client.post(BATCH, json=_review(client, pin)).json()["job_id"]
    _wait_job(client, job)
    row, = _rows(client)
    assert row["status"] == "review" and not row["best_job_ids"] and row["savings_usd"] is None
    retry, = [c for c in row["candidates"] if c["model"] == BALANCED]
    assert retry["job_id"] == job and retry["metrics"] is None
    url = "/api/datasets/" + pin["dataset_id"]
    revision = client.get(url).json()
    revision["thresholds"] = {"min_steps": 100}
    assert client.put(url, json=revision).is_success
    row, = _rows(client)
    assert row["version"] == 2 and not row["candidates"]
    client.upstream.set(_respond)
    _run(client, _preview(client, dict(pin, version=2), FAST, BALANCED))
    row, = _rows(client)
    assert not row["best_job_ids"] and all(c["metrics"]["thresholds"] == "fail" for c in row["candidates"])
    assert client.delete("/api/sessions/trace-0").is_success
    row, = _rows(client)
    assert "expired" in row["reason"] and not row["candidates"] and row["savings_pct"] is None


def test_unverified_critical_case_blocks_trial(proxy):
    client = _client(proxy)
    pin = _seed(client)
    url = "/api/datasets/" + pin["dataset_id"]
    revision = client.get(url).json()
    revision["cases"][1]["critical"] = True
    assert client.put(url, json=revision).is_success
    client.upstream.set(_respond)
    _run(client, _preview(client, dict(pin, version=2), FAST, BALANCED))
    row, = _rows(client)
    assert "critical" in row["reason"] and row["status"] == "unavailable"
