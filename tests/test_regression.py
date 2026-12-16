"""Regression reports, verified case policy, CI exit codes and scoped evidence."""
import json
import time
from unittest.mock import Mock

import httpx2 as httpx

from agenticledger import cli, regression_cli
from agenticledger.proxy.regression import grade

from .conftest import openai_response
from .test_batch_replay import _wait_job
from .test_dataset_replay import BATCH, _client, _review, _seed
from .test_datasets import capture, create
from .test_replay_comparisons import BALANCED, FAST, _preview, _run

URL = "/api/replay/regression"


def _output(key, content="correct", **kwargs):
    return dict(action_id=key, content=content, complete=True, **kwargs)


def _fixture(client):
    pin = _seed(client)
    url = "/api/datasets/" + pin["dataset_id"]
    cases = client.get(url).json()["cases"]
    return dict(pin, outputs=[_output(c["action_id"]) for c in cases if c.get("action_id") and c.get("verified_by")])


def test_same_model_saved_reports_can_block_a_new_failure_without_provider_calls(proxy):
    client = _client(proxy)
    pin = _seed(client)
    original = _run(client, _preview(client, pin, FAST, BALANCED))
    client.upstream.set(lambda r: httpx.Response(200, json=openai_response("private wrong answer")))
    candidate = _run(client, _preview(client, pin, FAST, BALANCED))
    before = len(client.upstream.requests)
    args = dict(pin, baseline_job_id=original["job_ids"][0], candidate_job_id=candidate["job_ids"][0])
    response = client.post(URL, json=args)
    assert response.is_success and response.headers["cache-control"] == "no-store"
    report = response.json()
    assert report["status"] == "block" and report["regressions"] == 2
    assert report["evaluated"] == report["excluded"] == 2
    assert report["previous"]["passed"] == 2 and report["current"]["passed"] == 0
    assert [f["case"] for f in report["failures"]] == [1, 3]
    assert "private" not in response.text and "correct" not in response.text
    args["candidate_job_id"], args["baseline_job_id"] = args["baseline_job_id"], args["candidate_job_id"]
    fixed = client.post(URL, json=args).json()
    assert fixed["status"] == "pass" and fixed["improvements"] == 2
    assert client.post(URL, json=dict(args, candidate_job_id=args["baseline_job_id"])).status_code == 400
    assert client.post(URL, json=dict(args, thresholds={})).status_code == 400
    assert client.post(URL, json=dict(args, outputs=[])).status_code == 400
    assert len(client.upstream.requests) == before
    assert client.delete("/api/sessions/trace-0").is_success
    assert client.post(URL, json=args).status_code == 409


def test_critical_case_status_is_versioned_and_cannot_be_changed_without_review(proxy):
    client = _client(proxy)
    a, b = capture(client), capture(client)
    cases = [dict(action_id=a, verify=True, checks={"contains": "wrong"}, critical=True),
             dict(action_id=b, verify=True, checks={"contains": "correct"})]
    url = create(client, cases, thresholds={"min_success_pct": 50})
    data = client.get(url).json()
    args = dict(dataset_id=data["dataset_id"], version=1, outputs=[_output(b), _output(a)])
    result = client.post(URL, json=args).json()
    assert result["thresholds"]["status"] == "pass" and result["regressions"] == 0
    assert result["status"] == "block" and result["critical_failures"] == 1
    exported = client.get(url + "/export").json()
    assert exported["cases"][0]["critical"] and "verified_by" not in exported["cases"][0]
    data["cases"][0]["critical"] = "no"
    assert client.put(url, json=data).status_code == 400
    data["cases"][0]["critical"] = False
    assert client.put(url, json=data).is_success
    revision = client.get(url).json()
    assert revision["verified_count"] == 1
    revision["cases"][0]["verify"] = True
    assert client.put(url, json=revision).is_success
    assert client.post(URL, json=dict(args, version=3)).json()["status"] == "pass"
    assert client.post(URL, json=args).json()["status"] == "block"


def test_improvement_cannot_offset_new_failure_or_missing_metrics(proxy):
    client = _client(proxy)
    a, b = capture(client), capture(client)
    cases = [dict(action_id=a, verify=True, checks={"contains": "wrong"}),
             dict(action_id=b, verify=True, checks={"contains": "correct"})]
    url = create(client, cases, thresholds={"min_success_pct": 50, "max_p95_latency_ms": 100})
    pin = dict(dataset_id=client.get(url).json()["dataset_id"], version=1)
    outputs = [_output(a, "wrong", latency_ms=50), _output(b, "wrong", latency_ms=50)]
    report = client.post(URL, json=dict(pin, outputs=outputs)).json()
    assert report["status"] == "block" and report["thresholds"]["status"] == "pass"
    assert report["regressions"] == report["improvements"] == 1
    outputs[1] = _output(b)
    result = client.post(URL, json=dict(pin, outputs=outputs)).json()
    assert result["thresholds"]["status"] == "insufficient" and result["status"] == "block"
    outputs[1]["latency_ms"] = 50
    assert client.post(URL, json=dict(pin, outputs=outputs)).json()["status"] == "pass"
    outputs[1]["complete"] = False
    assert client.post(URL, json=dict(pin, outputs=outputs)).json()["status"] == "block"


def test_output_coverage_types_and_expired_source_fail_closed(proxy):
    client = _client(proxy)
    body = _fixture(client)
    a, b = body["outputs"]
    for items in ([a], [a, _output("unknown")]):
        assert client.post(URL, json=dict(body, outputs=items)).status_code == 409
    for items in ([], [a, a], [a, {}], [a, dict(b, complete=1)], [a, dict(b, tool_calls=[{}])],
                  [a, dict(b, content="")], [a, dict(b, latency_ms=False)], [a, dict(b, cost_usd=-1)], [a, dict(b, arbitrary=True)]):
        assert client.post(URL, json=dict(body, outputs=items)).status_code == 400
    assert client.post(URL, json=dict(body, version=True)).status_code == 400
    assert client.post(URL, json=dict(body, version=10)).status_code == 404
    assert client.post(URL, json=body).json()["status"] == "pass"
    assert client.delete("/api/sessions/trace-0").is_success
    assert client.post(URL, json=body).status_code == 409


def test_failed_job_and_wrong_version_cannot_be_release_evidence(proxy):
    client = _client(proxy)
    pin = _seed(client)
    client.upstream.set(lambda r: httpx.Response(503, text="private provider error"))
    job_id = client.post(BATCH, json=_review(client, pin)).json()["job_id"]
    assert _wait_job(client, job_id)["report"]["failed"] == 2
    args = dict(pin, candidate_job_id=job_id)
    assert client.post(URL, json=args).status_code == 409
    url = "/api/datasets/" + pin["dataset_id"]
    assert client.put(url, json=client.get(url).json()).is_success
    assert client.post(URL, json=dict(args, version=2)).status_code == 400


def test_ci_tool_arguments_and_json_are_graded_without_persisting_outputs(proxy):
    client = _client(proxy)
    a = capture(client)
    url = create(client, [dict(action_id=a, verify=True, checks={
        "expected_tools": ["refund"], "expected_arguments": [{"amount": 89}],
        "expected_json": {"eligible": True}})])
    candidate = _output(a, '{"eligible": true}', tool_calls=[{"name": "refund", "arguments": {"amount": 89}}])
    args = dict(dataset_id=client.get(url).json()["dataset_id"], version=1, outputs=[candidate])
    assert client.post(URL, json=args).json()["status"] == "pass"
    candidate["tool_calls"][0]["arguments"]["amount"] = 95
    result = client.post(URL, json=args).json()
    assert result["status"] == "block" and result["failures"][0]["failed"] == ["arguments"]
    assert len(client.upstream.requests) == len(client.get("/session/returns").json()) == 1


def test_regression_cli_uses_viewer_key_and_no_output_text_in_logs(proxy, tmp_path, monkeypatch, capsys):
    client = _client(proxy)
    payload = _fixture(client)
    path = tmp_path / "outputs.json"
    path.write_text(json.dumps(payload))
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "secret-token")
    monkeypatch.setenv("AGENTICLEDGER_URL", "http://localhost:8101/")
    mock = Mock(side_effect=lambda url, **kw: client.post(URL, json=kw["json"]))
    monkeypatch.setattr(regression_cli.httpx, "post", mock)
    argv = ["regression", "--dataset", payload["dataset_id"], "--version", "1", "--outputs", str(path)]
    assert cli.main(argv) == 0
    assert "PASS" in capsys.readouterr().out
    assert mock.call_args.args[0] == "http://localhost:8101" + URL
    assert mock.call_args.kwargs["headers"]["x-agenticledger-api-key"] == "secret-token"
    assert not mock.call_args.kwargs["follow_redirects"]
    payload["outputs"][0]["content"] = "private failure"
    path.write_text(json.dumps(payload))
    assert cli.main([*argv, "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "block" and "private" not in captured.out
    path.write_text(json.dumps(dict(payload, version=2)))
    assert cli.main(argv) == 2 and mock.call_count == 2
    mock.side_effect = None
    for error in (httpx.Response(401, text="private"), httpx.Response(200, json={"status": "pass"})):
        mock.return_value = error
        assert cli.main([*argv[:-2], "--candidate", "job"]) == 2
    captured = capsys.readouterr()
    assert "secret-token" not in captured.err and "private" not in captured.err


def test_thousand_case_regression():
    cases = [dict(action_id=str(i), checks={"contains": "yes"}, verified_by="tester") for i in range(1000)]
    data = dict(cases=cases, thresholds={"min_steps": 1000})
    originals = {c["action_id"]: {"content": "yes"} for c in cases}
    outputs = {**originals, "999": {"content": "no"}}
    start = time.perf_counter()
    result = grade(data, originals, outputs)
    elapsed = time.perf_counter() - start
    assert result["evaluated"] == 1000 and result["regressions"] == 1
    assert result["failures"][0]["case"] == 1000 and result["status"] == "block"
    assert elapsed < 10



def test_viewer_can_check_a_release_without_dispatch_privileges(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = _client(proxy)
    client.headers["x-agenticledger-api-key"] = "master-key"
    body = _fixture(client)
    token = client.post("/api/tokens", json={"role": "viewer", "name": "ci"}).json()["token"]
    client.headers.clear()
    assert client.post(URL, json=body).status_code == 401
    client.headers["x-agenticledger-api-key"] = token
    assert client.post(URL, json=body).json()["status"] == "pass"
    assert client.post(BATCH, json={}).status_code == 403
    assert len(client.upstream.requests) == 3


def test_unreviewed_critical_case_cannot_be_silently_skipped(proxy):
    client = _client(proxy)
    a, b = capture(client), capture(client)
    url = create(client, [dict(action_id=a, verify=True, checks={"contains": "correct"}),
                          dict(action_id=b, critical=True)])
    pin = dict(dataset_id=client.get(url).json()["dataset_id"], version=1)
    assert client.post(URL, json=dict(pin, outputs=[_output(a)])).status_code == 409
