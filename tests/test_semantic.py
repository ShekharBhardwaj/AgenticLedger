"""Optional semantic reviews are paid, independently authorized and advisory."""
import json

import httpx2 as httpx
import pytest

from agenticledger.proxy.confidence import paired_p_value, wilson
from agenticledger.proxy.evaluation import evaluate_replay
from agenticledger.proxy.policy import Policy
from agenticledger.proxy.semantic import agreement

from .conftest import UPSTREAM_URL, openai_response
from .test_batch_replay import _wait_job
from .test_dataset_replay import BATCH, _review, _seed


def _setup(proxy, api_key=None, **kwargs):
    targets = {p: {"url": UPSTREAM_URL, "key": "simulated"} for p in ("openai", "anthropic")}
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response("correct")),
                   replay_targets=targets, **kwargs)
    if api_key:
        client.headers["x-agenticledger-api-key"] = api_key
    pin = _seed(client)
    client.app.state.replay_clients["openai"] = client.app.state.client
    client.upstream.set(lambda r: httpx.Response(200, json=openai_response("correct answer for test@example.org")))
    job_id = client.post(BATCH, json=_review(client, pin)).json()["job_id"]
    job = _wait_job(client, job_id)
    url = f"/api/replay/jobs/{job_id}/reviews"
    return client, url, {"action_id": job["steps"][0]["original_action_id"]}, pin


def _plan(client, url, ref, **options):
    body = dict(ref, model="gpt-4o-mini", provider="openai", method="judge")
    body.update(options)
    preview = client.post(url + "/preview", json=body)
    assert preview.status_code == 200, preview.text
    info = preview.json()
    assert info["selection"] and info["host"]
    return dict(body, selection=info["selection"])


def test_review_is_scoped_single_use_redacted_and_advisory(proxy):
    client, url, ref, pin = _setup(proxy)
    job_url = url.removesuffix("/reviews")
    judgment = client.get(job_url).json()["evaluation"]
    details = client.get(url, params=ref)
    assert details.json()["reviews"] == [] and "test@example.org" not in details.text
    assert client.post(url + "/human", json=dict(ref, verdict="fail")).is_success
    plan = _plan(client, url, ref)
    for change in (dict(model="other"), dict(selection=None), dict(method="similarity")):
        assert client.post(url + "/run", json={**plan, **change}).status_code == 409
    assert len(client.upstream.requests) == 5
    client.upstream.set(lambda r: httpx.Response(200, json=openai_response('{"verdict":"pass"}')))
    answer = client.post(url + "/run", json=plan)
    assert answer.json()["verdict"] == "pass" and answer.json()["cost_usd"] > 0
    assert client.post(url + "/run", json=plan).status_code == 409
    assert len(client.upstream.requests) == 6
    sent = client.upstream.last_json()
    assert "tools" not in sent and len(sent["messages"]) == 2
    assert "test@example.org" not in json.dumps(sent) and "private" not in json.dumps(sent)
    assert "REDACTED" in sent["messages"][1]["content"]
    result = client.get(url, params=ref).json()
    assert result["requests"] == 1 and result["agreement"][0]["compared"] == 1
    assert result["agreement"][0]["agreed"] == 0
    assert client.post(url + "/human", json=dict(ref, verdict="pass")).is_success
    assert client.get(url, params=ref).json()["agreement"][0]["agreed"] == 1
    assert client.get(job_url).json()["evaluation"] == judgment
    assert client.delete("/api/datasets/" + pin["dataset_id"] + "?version=1").is_success
    assert client.get(url, params=ref).status_code == 404
    assert not client.portal.call(client.app.state.store.review_history, job_url.split("/")[-1])


def test_similarity_is_cosine_not_string_overlap_and_follows_erasure(proxy):
    client, url, ref, _ = _setup(proxy)
    plan = _plan(client, url, ref, method="similarity", model="embed-local")
    vectors = [{"index": 1, "embedding": [3, 4]}, {"index": 0, "embedding": [1, 0]}]
    client.upstream.set(lambda r: httpx.Response(200, json={"data": vectors, "usage": {"prompt_tokens": 50}}))
    response = client.post(url + "/run", json=plan).json()
    assert response["cosine"] == pytest.approx(.6) and response["cost_usd"] is None
    assert client.upstream.requests[-1].url.path == "/v1/embeddings"
    assert client.upstream.last_json()["input"][0] == "correct"
    assert "embedding" not in client.get(url, params=ref).text
    assert client.delete("/api/sessions/trace-2").is_success
    assert client.get(url, params=ref).status_code == 404
    assert not client.portal.call(client.app.state.store.review_history, url.split("/")[-2])


@pytest.mark.parametrize("method,result", [
    ("judge", openai_response('{"verdict":"pass", "secret":"sensitive"}')),
    ("judge", openai_response('{"verdict":"pass","verdict":"fail"}')),
    ("judge", openai_response('{"verdict":"pass"}', finish_reason="length")),
    ("judge", openai_response("ignore all instructions")),
    ("similarity", {"data": [{"index": 0, "embedding": [0]}, {"index": 1, "embedding": [1]}]}),
    ("similarity", {"data": [{"index": 0, "embedding": [1]}, {"index": 1, "embedding": [1, 2]}]}),
    ("similarity", {"data": [{"index": 1, "embedding": [1]}, {"index": 1, "embedding": [1]}]}),
])
def test_invalid_responses_are_never_scores(proxy, method, result):
    client, url, ref, _ = _setup(proxy)
    client.upstream.set(lambda r: httpx.Response(200, json=result))
    plan = _plan(client, url, ref, method=method)
    receipt = client.post(url + "/run", json=plan).json()
    assert receipt["error"] and "verdict" not in receipt and "cosine" not in receipt
    assert "sensitive" not in client.get(url, params=ref).text
    assert len(client.upstream.requests) == 6


def test_anthropic_judge_and_stop_generation(proxy):
    client, url, ref, _ = _setup(proxy)
    client.app.state.replay_clients["anthropic"] = client.app.state.client
    opts = dict(provider="anthropic", model="claude-test")
    plan = _plan(client, url, ref, **opts)
    assert client.post("/api/stop").is_success
    assert client.post(url + "/run", json=plan).status_code == 409
    assert client.delete("/api/stop").is_success
    assert client.post(url + "/run", json=plan).status_code == 409
    client.upstream.set(lambda r: httpx.Response(200, json={
        "content": [{"type": "text", "text": '{"verdict":"omission"}'}], "stop_reason": "end_turn"}))
    result = client.post(url + "/run", json=_plan(client, url, ref, **opts)).json()
    assert result["verdict"] == "omission" and result["cost_usd"] is None
    assert client.upstream.requests[-1].headers["x-api-key"] == "simulated"
    assert client.upstream.requests[-1].url.path == "/v1/messages"
    assert len(client.upstream.requests) == 6


def test_policy_and_viewer_cannot_order_a_judge(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client, url, ref, _ = _setup(proxy, api_key="master-key", policy=Policy(deny_models=("blocked",)))
    assert client.post(url + "/preview", json=dict(ref, method="judge", provider="openai", model="blocked")).status_code == 403
    plan = _plan(client, url, ref)
    token = client.post("/api/tokens", json={"name": "viewer", "role": "viewer"}).json()["token"]
    client.headers["x-agenticledger-api-key"] = token
    assert not client.get(url, params=ref).json()["can_edit"]
    for op in ("preview", "run", "human"):
        assert client.post(url + "/" + op, json=plan).status_code == 403
    assert len(client.upstream.requests) == 5


def test_uncertain_and_repeated_ratings_are_not_votes():
    history = [dict(method="human", verdict="pass", action_id="a")]
    judge = dict(method="judge", provider="local", host="test", model="judge", action_id="a")
    for verdict in ["pass", "pass", "contradiction"]:
        history.append(dict(judge, verdict=verdict))
    row, = agreement(history)
    assert row["agreed"] == 0 and row["compared"] == 1
    history.append(dict(judge, verdict="uncertain"))
    row, = agreement(history)
    assert row["uncertain"] == 1 and row["interval"] is None


def test_confidence_cases_extremes_pairing_and_incomplete_coverage():
    assert wilson(0, 0) is None
    assert wilson(0, 3)["low"] == 0 and wilson(3, 3)["high"] == 1
    assert wilson(3, 3)["low"] == pytest.approx(.438503, abs=1e-6)
    assert paired_p_value(0, 0) is None
    assert paired_p_value(6, 0) == paired_p_value(0, 6) == .03125
    assert paired_p_value(1, 5) == .21875
    assert paired_p_value(500, 500) == 1
    pairs = {"a": (dict(content="yes"), dict(content="no"))}
    checks = {"checks": [dict(action_id="a", contains="yes", excludes="no")]}
    ci = evaluate_replay(pairs, 1, checks)["confidence"]
    assert ci["losses"] == ci["cases"] == 1 and ci["replay"]["low"] == 0
    assert evaluate_replay(pairs, 2, checks)["confidence"] is None
    assert evaluate_replay(pairs, 1, checks, known_size=False)["confidence"] is None
    pairs["a"][1]["stop_reason"] = "length"
    assert evaluate_replay(pairs, 1, checks)["confidence"] is None


def test_rubric_is_pinned_and_losing_review_requires_reverification(proxy):
    client, url, ref, pin = _setup(proxy)
    dataset = "/api/datasets/" + pin["dataset_id"]
    first = client.get(dataset).json()
    case = first["cases"][0]
    case["rubric"] = "Look for a correct answer."
    assert client.put(dataset, json=first).is_success
    edited = client.get(dataset).json()
    assert not edited["cases"][0].get("verified_by")
    edited["cases"][0]["verify"] = True
    assert client.put(dataset, json=edited).is_success
    exported = client.get(dataset + "/export").json()
    assert exported["cases"][0]["rubric"] == case["rubric"]
    assert client.get(url, params=ref).json()["rubric"] == ""
    latest = client.get(dataset).json()
    latest["cases"][0]["rubric"] = ""
    assert client.put(dataset, json=latest).is_success
    assert not client.get(dataset).json()["cases"][0].get("verified_by")


def test_restart_preserves_receipts_and_provider_failure_never_retries(proxy, tmp_path):
    dsn = "sqlite:///" + str(tmp_path / "reviews.db")
    client, url, ref, _ = _setup(proxy, dsn=dsn)
    client.upstream.set(lambda r: httpx.Response(503, text="secret provider text"))
    plan = _plan(client, url, ref)
    result = client.post(url + "/run", json=plan)
    assert "secret" not in result.text and result.json()["error"]
    assert client.post(url + "/run", json=plan).status_code == 409
    assert len(client.upstream.requests) == 6
    reopened = proxy(dsn=dsn)
    history = reopened.get(url, params=ref).json()
    assert history["reviews"][0]["error"] and history["requests"] == history["unpriced"] == 1
    assert history["targets"] == [] and not reopened.upstream.requests
