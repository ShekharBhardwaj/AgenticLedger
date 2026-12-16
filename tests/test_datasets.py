"""Versioned ground truth, provenance, retention and pinned replay checks."""
import httpx2 as httpx
import pytest

from agenticledger.proxy.redact import build_redactor

from .conftest import openai_response
from .test_batch_replay import _wait_job

ROOT = "/api/datasets"


def create(client, cases, **fields):
    r = client.post(ROOT, json={"name": "Returns", "cases": cases, **fields})
    assert r.is_success, r.text
    return ROOT + "/" + r.json()["dataset_id"]


def capture(client):
    response = client.post("/v1/chat/completions", headers={"x-agenticledger-session-id": "returns"},
                           json={"model": "gpt-4o", "messages": [{"role": "user", "content": "private input"}]})
    return response.headers["x-agenticledger-action-id"]


def test_review_revisions_and_typed_changes(proxy):
    client = proxy()
    case = {"input": "Does the policy apply?", "checks": {"expected_json": {"result": True}},
            "verified_by": "forged", "verified_at": 1}
    url = create(client, [case], tags=["support", "support"])
    draft = client.get(url).json()
    assert draft["tags"] == ["support"] and draft["verified_count"] == 0
    draft["cases"][0].update(verify=True, source="business_rule", note="Policy 4")
    assert client.put(url, json=draft).json()["version"] == 2
    assert client.put(url, json=draft).status_code == 409
    assert client.delete(url + "?version=1").status_code == 409
    reviewed = client.get(url).json()
    assert reviewed["cases"][0]["verified_by"] == "open"
    reviewed["name"] = "Policy"
    assert client.put(url, json=reviewed).is_success
    renamed = client.get(url).json()
    assert renamed["cases"] == reviewed["cases"]
    renamed["cases"][0]["checks"]["expected_json"]["result"] = 1
    assert client.put(url, json=renamed).is_success
    assert client.get(url).json()["verified_count"] == 0
    assert client.get(url + "?version=2").json()["cases"] == reviewed["cases"]
    assert [v["version"] for v in client.get(url).json()["versions"]] == [4, 3, 2, 1]
    assert client.delete(url + "?version=4").is_success
    assert client.get(url + "?version=2").status_code == 404


def test_import_never_trusts_reviews_and_redacts_content(proxy):
    client = proxy(redactor=build_redactor("", '["internal-id"]'))
    url = create(client, [{"input": "user@example.org", "note": "internal-id",
                           "checks": {"contains": "hello"}}], tags=["user@example.org"])
    draft = client.get(url).json()
    draft["cases"][0]["verify"] = True
    assert client.put(url, json=draft).is_success
    export = client.get(url + "/export")
    assert "internal-id" not in export.text and "user@example" not in export.text
    assert "verified_by" not in export.text and export.headers["cache-control"] == "no-store"
    data = export.json()
    data["cases"][0].update(verified_by="admin", verify=True, checks={"contains": "user@example.com"})
    imported = client.post(ROOT + "/import", json=data)
    copy = client.get(ROOT + "/" + imported.json()["dataset_id"])
    assert copy.json()["verified_count"] == 0 and "user@example" not in copy.text
    assert client.get(url).json()["verified_count"] == 1
    assert client.post(ROOT + "/import", json={"format": "unknown"}).status_code == 400


def test_verified_replay_pins_version_and_erasure_follows_original(proxy):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response('{"days":18,"ok":true}')),
                   replay_api_key="synthetic")
    aid = capture(client)
    case = {"action_id": aid}
    url = create(client, [case])
    assert "private input" not in client.get(url + "/export").text
    draft = client.get(url).json()
    draft["cases"][0].update(checks={"exact": '{ "ok":true, "days": 18 }'}, verify=True,
                             source="outcome", note="Order 4821")
    assert client.put(url, json=draft).is_success
    matches = client.post(ROOT + "/matches", json={"action_ids": [aid]}).json()
    assert len(matches) == 1 and matches[0]["version"] == 2
    client.upstream.set(lambda r: httpx.Response(200, json=openai_response(
        '{"days":2,"ok":true}', model="gpt-4o-mini")))
    job = client.post("/api/replay/batch", json={"session_id": "returns", "model": "gpt-4o-mini"})
    job_id = job.json()["job_id"]
    result = _wait_job(client, job_id)
    replay_id = result["steps"][0]["replay_action_id"]
    assert client.post(ROOT, json={"name": "copies", "cases": [{"action_id": replay_id}]}).status_code == 400
    evaluate = f"/api/replay/jobs/{job_id}/evaluate"
    pin = {"dataset_id": draft["dataset_id"]}
    assert client.post(evaluate, json=pin).status_code == 400
    assert client.post(evaluate, json=dict(pin, version=1)).status_code == 400
    checked = client.post(evaluate, json=dict(pin, version=2)).json()
    assert checked["dataset"]["version"] == 2
    assert checked["original_passed"] == 1 and checked["replay_passed"] == 0
    assert checked["recommendation"] == "keep" and len(client.upstream.requests) == 2
    assert client.delete("/api/sessions/returns").is_success
    for version in [1, 2]:
        remaining = client.get(f"{url}?version={version}").json()
        assert remaining["cases"] == [] and remaining["case_count"] == 0 and remaining["original_count"] == 1


@pytest.mark.parametrize("case", [
    {"input": "test", "verify": True}, {"input": "test", "checks": {"reference": True}},
    {"input": "test", "verify": True, "checks": {"expected_tools": []}},
    {"input": "test", "verify": True, "checks": {"contains": "user@example.org"}},
    {"input": "test", "checks": {"expected_json": {"user@example.com": "s"}}},
    {"input": "test", "verify": True, "checks": {"exact": "OK"}, "source": "external"},
    {"input": "test", "action_id": "ambiguous"}, {"input": "test", "checks": {"exact": 1}},
])
def test_invalid_cases_are_atomic(proxy, case):
    client = proxy()
    assert client.post(ROOT, json={"name": "x", "cases": [{"input": "valid"}, case]}).status_code == 400
    assert not client.get(ROOT).json()["datasets"]


def test_roles_and_capture_level(proxy, monkeypatch):
    data = {"name": "x", "cases": [{"input": "a"}]}
    assert proxy(capture_level="metadata").post(ROOT, json=data).status_code == 403
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    master = {"x-agenticledger-api-key": "master-key"}
    token = client.post("/api/tokens", json={"name": "v", "role": "viewer"}, headers=master).json()["token"]
    viewer = {"x-agenticledger-api-key": token}
    assert client.get(ROOT).status_code == 401
    assert not client.get(ROOT, headers=viewer).json()["can_edit"]
    assert client.post(ROOT, json=data, headers=viewer).status_code == 403
    assert client.post(ROOT + "/import", json=data, headers=viewer).status_code == 403
    assert client.delete(ROOT + "/hidden?version=1", headers=viewer).status_code == 403


async def test_revision_race_and_missing_source_roll_back(store):
    import asyncio

    from agenticledger.proxy.dataset_store import VersionConflict

    header = dict(dataset_id="example", version=1, project=None, name="One", tags=[],
                  created_by="reviewer", created_at=10, cases=[{"input": "A"}])
    results = await asyncio.gather(store.save_dataset(header), store.save_dataset(header),
                                   return_exceptions=True)
    assert results.count(None) == 1 and sum(isinstance(r, VersionConflict) for r in results) == 1
    with pytest.raises(VersionConflict):
        await store.save_dataset(dict(header, version=2, cases=[{"input": "B"}, {"action_id": "gone"}]))
    assert [d["version"] for d in await store.dataset_versions("example")] == [1]
    assert await store.dataset_cases("example", 2) == []


def test_duplicates_and_imported_calls_must_resolve_locally(proxy):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))
    case = {"action_id": capture(client)}
    assert client.post(ROOT, json={"name": "dup", "cases": [case, case]}).status_code == 400
    url = create(client, [case])
    transfer = client.get(url + "/export").json()
    assert client.delete("/api/sessions/returns").is_success
    assert client.post(ROOT + "/import", json=transfer).status_code == 404
    assert client.get(url).json()["cases"] == []
