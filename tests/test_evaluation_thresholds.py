"""Independent replay metrics and pinned acceptance criteria."""
import sqlite3

import pytest

from agenticledger.proxy.evaluation import evaluate_replay
from agenticledger.proxy.store import Store
from agenticledger.proxy.thresholds import p95_latency, validate_thresholds


def answer(model="original", price=0.1, **overrides):
    return dict({"content": "approved", "model_id": model, "cost_usd": price,
                 "latency_ms": 120, "tool_calls": [{"name": "lookup", "arguments": {"id": 5}}]},
                **overrides)


def grade(thresholds, *, rule=None, replay=None, original=None, total=1, known_size=True):
    pair = (original or answer(), replay or answer("other", 0.04))
    checks = [{"action_id": "x", **(rule or {"contains": "approved", "expected_tools": ["lookup"]})}]
    return evaluate_replay({"x": pair}, total, {"checks": checks, "thresholds": thresholds},
                           known_size=known_size)


def test_inclusive_thresholds_and_metric_details():
    targets = {"min_success_pct": 100, "min_quality_pct": 100, "min_tool_accuracy_pct": 100,
               "min_savings_pct": 60, "max_p95_latency_ms": 120, "max_cost_per_pass_usd": .04,
               "min_steps": 1}
    result = grade(targets)
    assert result["recommendation"] == "trial" and result["thresholds"]["status"] == "pass"
    rows = result["thresholds"]["results"]
    assert {row["metric"]: row["actual"] for row in rows} == targets
    assert all(r["status"] == "pass" and r["actual"] == r["target"] for r in rows)
    assert result["replay_checks_passed"] == result["checks_evaluated"] == 2
    assert result["replay_success_rate"] == result["replay_tool_accuracy"] == 1
    assert result["replay_cost_per_pass_usd"] == .04
    assert grade({})["thresholds"] == {"status": "not_configured", "results": []}


@pytest.mark.parametrize("thresholds", [
    {"min_savings_pct": 60.001}, {"max_p95_latency_ms": 119.999}, {"max_cost_per_pass_usd": .039},
    {"min_steps": 2},
])
def test_threshold_miss_blocks_even_a_correct_cheaper_replay(thresholds):
    result = grade(thresholds)
    assert result["recommendation"] == "keep"
    assert result["thresholds"]["status"] == result["thresholds"]["results"][0]["status"] == "fail"


def test_missing_metrics_and_incomplete_batches_do_not_pass():
    for result in (
        grade({"min_tool_accuracy_pct": 80}, rule={"contains": "approved"}),
        grade({"max_p95_latency_ms": 500}, replay=answer("other", .04, latency_ms=None)),
        grade({"min_savings_pct": 0}, original=answer(price=0)),
        grade({"min_savings_pct": 0}, replay=answer("other", None)),
    ):
        assert result["thresholds"]["status"] == "insufficient"
        assert result["thresholds"]["results"][0]["status"] == "unavailable"
        assert result["thresholds"]["results"][0]["actual"] is None
        assert result["recommendation"] != "trial"
    for args in ({"total": 2}, {"known_size": False}, {"replay": answer("other", .04, stop_reason="length")},
                 {"rule": {"excludes": "bad"}}):
        result = grade({"min_savings_pct": 10}, **args)
        assert result["thresholds"]["status"] == "insufficient"
        assert result["recommendation"] == "insufficient"


def test_partial_score_cannot_hide_a_regression_and_counts_cost_of_failures():
    pairs = {str(i): (answer(), answer("other", .04, content="denied" if i == 0 else "approved"))
             for i in range(3)}
    checks = [{"action_id": key, "contains": "approved", "expected_tools": ["lookup"]} for key in pairs]
    result = evaluate_replay(pairs, 3, {"checks": checks, "thresholds": {
        "min_success_pct": 66.67, "min_quality_pct": 83.33, "max_cost_per_pass_usd": .06}})
    rows = {row["metric"]: row for row in result["thresholds"]["results"]}
    assert rows["min_success_pct"]["status"] == "fail"
    assert rows["min_quality_pct"]["status"] == "pass"
    assert rows["max_cost_per_pass_usd"]["actual"] == .06
    assert result["regressions"] == 1 and result["improvements"] == 0
    relaxed = evaluate_replay(pairs, 3, {"checks": checks, "thresholds": {"min_success_pct": 50}})
    assert relaxed["thresholds"]["status"] == "pass" and relaxed["recommendation"] == "keep"


def test_latency_nearest_rank_and_unknown_values():
    assert p95_latency([{"latency_ms": n} for n in range(20, 0, -1)]) == 19
    for n in (None, -1, "120", False, float("inf"), float("nan")):
        assert p95_latency([answer(), answer(latency_ms=n)]) is None


@pytest.mark.parametrize("invalid", [
    None, [], {"extra": 1}, {"min_success_pct": True}, {"min_steps": 0}, {"min_steps": 2.5},
    {"min_quality_pct": -1}, {"min_savings_pct": 101}, {"max_p95_latency_ms": float("inf")},
    {"min_tool_accuracy_pct": "100"}, {"max_cost_per_pass_usd": float("nan")},
])
def test_reject_invalid_thresholds(invalid):
    with pytest.raises(ValueError):
        validate_thresholds(invalid)


def test_arguments_use_order_and_typed_values_and_forbidden_text_is_case_insensitive():
    rule = {"expected_tools": ["lookup"], "expected_arguments": [{"id": 5}], "excludes": "denied"}
    replay = answer("other", .02, tool_calls=[{"function": {"name": "lookup", "arguments": '{"id": 5}'}}])
    assert grade({}, rule=rule, replay=replay)["recommendation"] == "trial"
    extra = [*replay["tool_calls"], {"function": {"arguments": "{}"}}]
    assert grade({}, rule=rule, replay=dict(replay, tool_calls=extra))["recommendation"] == "keep"
    for args in ('{"id":"5"}', "invalid", None):
        replay.update(tool_calls=[{"name": "lookup", "arguments": args}], content="DENIED")
        result = grade({}, rule=rule, replay=replay)
        assert result["recommendation"] == "keep"
        assert {c["kind"]: c["replay"] for c in result["steps"][0]["checks"]} == {
            "tools": True, "arguments": False, "excludes": False}
    calls = [{"name": "first", "arguments": {}}, {"name": "second", "arguments": {}}]
    result = grade({}, rule={"expected_tools": ["first", "second"], "expected_arguments": [{}, {}]},
                   original=answer(tool_calls=calls), replay=answer("other", .03, tool_calls=calls[::-1]))
    assert result["recommendation"] == "keep"


@pytest.mark.parametrize("bad", [{"expected_arguments": [{}]}, {"excludes": " "},
                                {"expected_tools": ["t"], "expected_arguments": []},
                                {"expected_tools": ["t"], "expected_arguments": [1]}])
def test_malformed_new_checks_are_rejected(bad):
    with pytest.raises(ValueError):
        grade({}, rule=bad)


def test_thresholds_survive_versions_import_export_and_unrelated_edits(proxy):
    client = proxy()
    data = {"name": "Returns", "cases": [{"input": "question", "checks": {"contains": "approved"},
                                         "verify": True}], "thresholds": {"min_steps": 10}}
    created = client.post("/api/datasets", json=data).json()
    url = "/api/datasets/" + created["dataset_id"]
    first = client.get(url).json()
    assert first["thresholds"] == {"min_steps": 10}
    first["thresholds"] = {"min_steps": "unknown"}
    assert client.put(url, json=first).status_code == 400
    first["thresholds"] = {"min_steps": 5}
    assert client.put(url, json=first).is_success
    latest = client.get(url).json()
    assert latest["verified_count"] == 1
    del latest["thresholds"]
    assert client.put(url, json=latest).is_success
    assert client.get(url).json()["thresholds"] == {"min_steps": 5}
    assert client.get(url + "?version=1").json()["thresholds"] == {"min_steps": 10}
    exported = client.get(url + "/export").json()
    imported = client.post("/api/datasets/import", json=exported).json()
    copy = client.get("/api/datasets/" + imported["dataset_id"]).json()
    assert copy["thresholds"] == {"min_steps": 5} and copy["verified_count"] == 0


async def test_phase_6a_upgrade_preserves_existing_versions(tmp_path):
    db = tmp_path / "previous.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE eval_versions (dataset_id TEXT, version INTEGER, name TEXT,
            project TEXT, tags TEXT, created_at REAL, created_by TEXT, original_count INTEGER,
            PRIMARY KEY (dataset_id, version))""")
        conn.execute("INSERT INTO eval_versions VALUES ('set',1,'Existing',NULL,'[]',1,'editor',0)")
    for _ in range(2):
        store = await Store.connect("sqlite:///" + str(db))
        try:
            previous = (await store.dataset_versions("set"))[0]
            assert previous["name"] == "Existing" and previous["thresholds"] == {}
        finally:
            await store.close()
