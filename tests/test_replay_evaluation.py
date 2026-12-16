"""Check retained responses without sending more requests to a model."""

import json

import httpx2 as httpx
import pytest

from agenticledger.proxy.evaluation import evaluate_replay
from agenticledger.proxy.replay import score_replay

from .conftest import openai_response
from .test_batch_replay import _wait_job


def _answer(text="done", model="baseline", cost=0.01, tools=None):
    return {"model_id": model, "content": text, "cost_usd": cost, "tool_calls": tools}


def test_observed_overlap_is_separate_from_tool_sequence_and_arguments():
    tools = [{"name": "lookup", "arguments": {"a": 1, "b": False}}]
    original = _answer("red red green", tools=tools)
    replay = [{"function": {"name": "lookup", "arguments": '{"b":false,"a":1}'}}]
    score = score_replay(original, "RED green green", replay)
    assert score["text_similarity"] == pytest.approx(2 / 3, abs=1e-6)
    assert score["match"] and score["tool_sequence_match"] and score["tool_arguments_match"]
    replay[0]["function"]["arguments"] = '{"a":1,"b":0}'
    assert not score_replay(original, "", replay)["tool_arguments_match"]
    duplicate = score_replay(original, None, tools * 2)
    assert duplicate["match"] and not duplicate["tool_sequence_match"]
    assert duplicate["text_similarity"] is None
    assert score_replay({}, "hello", None)["tool_arguments_match"] is None


def test_required_json_is_structural_with_boolean_types_and_ordered_arrays():
    before = _answer('{"items":[{"passed":1}]}')
    after = _answer('{"items":[{"passed":true,"score":1}],"id":42}', "candidate", 0)
    rule = {"action_id": "a", "expected_json": {"items": [{"passed": True}]}, "expected_tools": []}
    result = evaluate_replay({"a": (before, after)}, 1, {"checks": [rule]})
    assert result["original_passed"] == 0 and result["replay_passed"] == 1
    assert result["original_quality"] == 0.5 and result["replay_quality"] == 1
    assert result["recommendation"] == "trial"
    assert result["savings_usd"] == 0.01
    assert result["tools_evaluated"] == result["replay_tools_correct"] == 1


def test_accuracy_counts_tool_multiplicity_and_preserves_step_regressions():
    one = _answer(None, tools=[{"name": "lookup"}])
    two = _answer(None, "candidate", 0.001, [{"name": "lookup"}] * 2)
    pairs = {"a": (one, two), "b": (_answer("wrong"), _answer("yes", "candidate", 0.001))}
    result = evaluate_replay(pairs, 2, {"checks": [
        {"action_id": "a", "expected_tools": ["lookup"]}, {"action_id": "b", "contains": "yes"}]})
    assert result["original_passed"] == result["replay_passed"] == 1
    assert result["original_tools_correct"] == 1 and result["replay_tools_correct"] == 0
    assert result["recommendation"] == "keep" and result["savings_usd"] > 0


@pytest.mark.parametrize(("total", "target", "expected"), [
    (2, _answer("done", "other", 0), "insufficient"),
    (1, _answer("done", "other", None), "insufficient"),
    (1, _answer("done", "baseline", 0), "insufficient"),
    (1, _answer("done", "other", 0.02), "keep"),
    (1, _answer("wrong", "other", 0), "keep"),
    (1, _answer("done", "other", 0), "trial"),
])
def test_trial_requires_a_complete_priced_improvement(total, target, expected):
    result = evaluate_replay({"s": (_answer(), target)}, total,
                             {"checks": [{"action_id": "s", "contains": "DONE"}]})
    assert result["recommendation"] == expected
    if target["cost_usd"] is None:
        assert result["savings_usd"] is result["replay_cost_usd"] is None


@pytest.mark.parametrize("bad", [None, [], {}, {"contains": ""}, {"contains": 1},
                                {"expected_json": {}}, {"expected_tools": "lookup"},
                                {"expected_tools": [""]}, {"unknown": True}])
def test_reject_malformed_rules(bad):
    rule = {"action_id": "a", **bad} if isinstance(bad, dict) else bad
    with pytest.raises(ValueError):
        evaluate_replay({"a": (_answer(), _answer())}, 1, {"checks": [rule]})


def test_evaluation_uses_the_complete_retained_pair_and_no_new_provider_calls(proxy):
    source = json.dumps({"padding": "x" * 1000, "status": "done"})
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response(source)),
                   replay_api_key="synthetic")
    original = client.post("/v1/chat/completions", headers={"x-agenticledger-session-id": "eval"},
                           json={"model": "gpt-4o", "messages": [{"role": "user", "content": "q"}]})
    action = original.headers["x-agenticledger-action-id"]
    client.upstream.set(lambda r: httpx.Response(
        200, json=openai_response(source, model="gpt-4o-mini")))
    batch = client.post("/api/replay/batch", json={"session_id": "eval", "model": "gpt-4o-mini"})
    job = _wait_job(client, batch.json()["job_id"])
    assert "done" not in job["steps"][0]["original_content"]
    client.app.state.replay_jobs.clear()
    url = f"/api/replay/jobs/{job['job_id']}/evaluate"
    check = {"action_id": action, "contains": "Done", "expected_json": {"status": "done"}}
    response = client.post(url, json={"checks": [check]})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["recommendation"] == "trial"
    assert response.json()["original_quality"] == response.json()["replay_quality"] == 1
    assert "padding" not in response.text
    assert client.post(url, json={"checks": [check, check]}).status_code == 400
    assert client.post(url, json={"checks": [{**check, "action_id": "foreign"}]}).status_code == 400
    assert client.post(url, content="{").status_code == 400
    assert client.delete("/api/sessions/eval").is_success
    assert client.post(url, json={"checks": [check]}).status_code == 404
    assert len(client.upstream.requests) == 2


@pytest.mark.parametrize("failure", [{"stop_reason": "length"}, {"stop_reason": "max_tokens"},
                                     {"stop_reason": "incomplete"}, {"status_code": 503},
                                     {"error_detail": "stream_error: upstream dropped"}])
def test_partial_response_with_expected_text_never_passes(failure):
    after = {**_answer("done", "cheap", 0), **failure}
    result = evaluate_replay({"s": (_answer(), after)}, 1,
                             {"checks": [{"action_id": "s", "contains": "done"}]})
    assert result["replay_passed"] == 0
    assert result["recommendation"] == "insufficient"


def test_no_positive_expectation_or_unknown_legacy_size_prevents_trial():
    pairs = {"a": (_answer(), _answer("done", "cheap", 0))}
    rule = {"action_id": "a", "expected_tools": []}
    assert evaluate_replay(pairs, 1, {"checks": [rule]})["recommendation"] == "insufficient"
    rule["contains"] = "done"
    assert evaluate_replay(pairs, 1, {"checks": [rule]}, known_size=False)["recommendation"] == "insufficient"


async def test_exact_pair_identity_pending_ambiguity_and_erased_step_coverage(store):
    from agenticledger.proxy.replay import rebuild_replay

    from .test_store import make_req, make_resp, save_call

    for i in range(2):
        await save_call(store, action_id=f"o{i}", session_id="source", user_id=f"user{i}")
    job = {"job_id": "example", "scope": "session", "ref_id": "source", "model": "candidate",
           "provider": "openai", "started_at": 1, "replay_session_id": "target"}
    await store.start_replay(job, await store.get_session("source"))
    for i in range(2):
        for k in ("first", "second"):
            await save_call(store, action_id=k + str(i), req=make_req(model_id="candidate"),
                            resp=make_resp(content=k), session_id="target",
                            parent_action_id=f"o{i}", framework="replay")
    await store.record_replay("example", 0, {"replay_action_id": "first0", "status": "ok"})
    stored, = await store.list_replays(job_id="example")
    result = await rebuild_replay(store, stored)
    assert result["steps"][0]["replay_content"] == "first"
    assert result["steps"][1]["status"] == "cancelled"
    await store.delete_user("user1")
    retained, = await store.list_replays(job_id="example")
    assert retained["total"] == 1 and retained["initial_total"] == 2


def test_reference_matches_full_json_and_exact_tool_arguments_without_executing():
    original = _answer('{"delivered": true, "items": 3}', tools=[{"name": "track", "arguments": {"id": 1}}])
    candidate = _answer('{"items":3,"delivered":true}', "cheap", 0.001,
                        [{"name": "track", "arguments": '{"id":1}'}])
    checks = {"checks": [{"action_id": "a", "reference": True}]}
    assert evaluate_replay({"a": (original, candidate)}, 1, checks)["recommendation"] == "trial"
    candidate["tool_calls"][0]["arguments"] = '{"id":2}'
    result = evaluate_replay({"a": (original, candidate)}, 1, checks)
    assert result["recommendation"] == "keep"
    assert not next(c["replay"] for c in result["steps"][0]["checks"] if c["kind"] == "arguments")
    checks["checks"][0]["contains"] = "true"
    with pytest.raises(ValueError):
        evaluate_replay({"a": (original, candidate)}, 1, checks)


def test_reference_long_answers_and_invalid_tool_arguments():
    checks = {"checks": [{"action_id": "a", "reference": True}]}
    a, b = _answer("a" * 500 + "1"), _answer("a" * 500 + "2", "cheap", 0)
    assert evaluate_replay({"a": (a, b)}, 1, checks)["recommendation"] == "keep"
    for call in (a, b):
        call["content"] = None
        call["tool_calls"] = [{"name": "lookup", "arguments": "broken"}]
    assert evaluate_replay({"a": (a, b)}, 1, checks)["recommendation"] == "insufficient"


def test_shared_failure_calls_for_review():
    pairs = {"s": (_answer(), _answer("done", "other", 0.001))}
    checks = {"checks": [{"action_id": "s", "contains": "pending"}]}
    assert evaluate_replay(pairs, 1, checks)["recommendation"] == "review"
