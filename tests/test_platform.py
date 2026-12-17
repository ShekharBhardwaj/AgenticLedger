import json

import pytest

from agenticledger.proxy import platform_admin
from agenticledger.proxy.managed import fleet, verify
from agenticledger.proxy.platform_admin import validate

from .test_agents import ADMIN
from .test_budget_reservation import BODY, _ok

PLAN = dict(account="north", plan="trial", included=1, base_cents=400, per_thousand_cents=500)
KEY = "local-signing-key" * 2
ROOT = "/api/platform"


def test_manifest_isolates_tenants_and_backends():
    image = "example.org/ledger@sha256:" + "a" * 64
    price = {k: v for k, v in PLAN.items() if k != "account"}
    tenant = dict(id="north", billing=price, queue=True)
    items = fleet(dict(image=image, tenants=[tenant, dict(id="south")]))["items"]
    assert len(items) == 12
    for index, name in enumerate(("north", "south")):
        group = items[index * 6:(index + 1) * 6]
        assert all(r["metadata"]["namespace"] == "ledger-" + name for r in group[1:])
        policy, replicas = group[-2]["spec"], group[-1]["spec"]
        assert policy["podSelector"]["matchLabels"] == {"agenticledger.io/backend": "true"}
        assert policy["ingress"][0]["from"] == [{"podSelector": replicas["selector"]}]
        assert replicas["selector"]["matchLabels"]["app.kubernetes.io/instance"] == name
        env = {v["name"]: v for v in replicas["template"]["spec"]["containers"][0]["env"]}
        if name == "north":
            assert json.loads(env["AGENTICLEDGER_BILLING"]["value"]) == PLAN
            for key in ("BILLING_KEY", "HANDOFF_KEY"):
                assert env["AGENTICLEDGER_" + key]["valueFrom"]["secretKeyRef"]["key"] == key
        else:
            assert "AGENTICLEDGER_BILLING" not in env
    for tenants in ([], [tenant] * 2, [dict(tenant, billing=PLAN)], [{"id": "north", "queue": "on"}]):
        with pytest.raises(ValueError):
            fleet(dict(image=image, tenants=tenants))


def test_billing_opt_in(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    c = proxy()
    assert c.get(ROOT, headers=ADMIN).json()["months"] == []
    assert c.get(ROOT + "/statements/2026-01", headers=ADMIN).status_code == 404
    with pytest.raises(ValueError):
        proxy(billing_config=PLAN)
    for plan in (dict(PLAN, base_cents=True), {}, dict(PLAN, included=-1), dict(PLAN, extra=True)):
        with pytest.raises(ValueError):
            validate(plan)


def test_signed_meter_survives_retention_and_rollover(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    monkeypatch.setenv("AGENTICLEDGER_BILLING_KEY", KEY)
    monkeypatch.setenv("AGENTICLEDGER_INGEST_KEY", "ingest-secret")
    monkeypatch.setattr(platform_admin, "month_now", lambda: "2026-04")
    c = proxy(handler=_ok, billing_config=json.dumps(PLAN))
    assert c.get(ROOT).status_code in (401, 403)
    assert c.get(ROOT, headers=ADMIN).json()["current"]["requests"] == 0
    assert c.post("/v1/chat/completions", json=BODY).status_code in (401, 403)
    for _ in range(2):
        reply = c.post("/v1/chat/completions", json=BODY, headers={"x-agenticledger-ingest-key": "ingest-secret"})
        assert reply.is_success
    report = c.get(ROOT, headers=ADMIN).json()
    assert report["checks"]["first_capture"]
    assert report["current"]["requests"] == 2
    assert report["current"]["total_cents"] == 401
    assert report["current"]["provisional"]
    store = c.app.state.store
    rows = c.portal.call(store._dataset_read, "SELECT session_id FROM llm_calls", [])
    c.portal.call(store.delete_sessions, [r["session_id"] for r in rows])
    monkeypatch.setattr(platform_admin, "month_now", lambda: "2026-05")
    after = c.get(ROOT, headers=ADMIN).json()
    assert not after["checks"]["first_capture"]
    assert after["months"] == ["2026-05", "2026-04"]
    assert after["current"]["requests"] == 0
    data = c.get(ROOT + "/statements/2026-04", headers=ADMIN).json()
    assert verify(data, KEY) and not verify(data, KEY + "x")
    assert data["document"]["requests"] == 2 and not data["document"]["provisional"]
    data["document"]["requests"] = 3
    assert not verify(data, KEY)
    assert "usage_statement" in c.get("/api/audit", headers=ADMIN).text
