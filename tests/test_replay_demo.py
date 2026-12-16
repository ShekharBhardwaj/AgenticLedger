"""The local support demo uses real replay storage and scripted transport."""

import runpy
from pathlib import Path

from starlette.testclient import TestClient

from agenticledger.proxy import pricing

from .test_batch_replay import _wait_job


def test_support_demo_saved_and_new_comparisons():
    demo = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "replay_demo.py"))
    pricing._apply_overrides(demo["RATES"])
    with TestClient(demo["demo_app"]("sqlite:///:memory:", "http://127.0.0.1:8097")) as client:
        def check(job_id):
            job = _wait_job(client, job_id)
            assert job["report"]["replayed"] == 2
            assert job["steps"][0]["score"]["tool_arguments_match"]
            rules = [{"action_id": row["original_action_id"], "reference": True} for row in job["steps"]]
            return client.post(f"/api/replay/jobs/{job_id}/evaluate", json={"checks": rules}).json()

        assert check("4821-demo-fast")["recommendation"] == "keep"
        assert check("4821-demo-balanced")["recommendation"] == "trial"
        datasets = {d["name"]: d for d in client.get("/api/datasets").json()["datasets"]}
        dataset = datasets["Return window"]
        assert datasets["Support desk"]["verified_count"] == 3
        assert dataset["verified_count"] == 2
        pin = {"dataset_id": dataset["dataset_id"], "version": dataset["version"]}
        for model, expected in [("demo-fast", "keep"), ("demo-balanced", "trial")]:
            report = client.post(f"/api/replay/jobs/4821-{model}/evaluate", json=pin).json()
            assert report["evaluated"] == report["original_passed"] == 2
            assert report["recommendation"] == expected
            assert report["thresholds"]["status"] == ("pass" if expected == "trial" else "fail")
            assert report["replay_p95_latency_ms"] == (360 if expected == "trial" else 180)
            assert client.post(f"/api/replay/jobs/4821-{model}/evaluate",
                               json=dict(pin, thresholds={})).status_code == 400
        assert check("5183-demo-fast")["recommendation"] == "trial"
        opts = {"session_id": "refund-7332", "provider": "openai", "model": "demo-fast"}
        preview = client.get("/api/replay/preview", params=opts).json()
        assert preview["estimated_cost_usd"] > 0 and not preview["blocked"]
        job = client.post("/api/replay/batch", json=dict(opts, selection=preview["selection"])).json()
        evaluation = check(job["job_id"])
        assert evaluation["original_passed"] == 2 and evaluation["replay_passed"] == 1
        assert evaluation["recommendation"] == "keep" and evaluation["savings_usd"] > 0
