"""Cross-worker admission, policy precedence and auditable one-use approval grants."""
import asyncio
import time
from contextlib import AsyncExitStack

import httpx2 as httpx
import pytest

from agenticledger.config import _file_values
from agenticledger.proxy.app import create_app
from agenticledger.proxy.governance import HEADER, Governance
from agenticledger.proxy.redact import Redactor

from .conftest import UPSTREAM_URL, _default_test_dsn, openai_response, openai_sse
from .test_budget_reservation import BODY, _estimate, _ok

CHAT = "/v1/chat/completions"
API = "/api/governance"
DECISIONS = API + "/approvals/"
RULE = {"name": "Large model", "effect": "approve", "model": "gpt-4o"}
CONFIG = {"rules": [RULE]}
SHARED = {"shared_budgets": True}
DECISION = {"decision": "approved", "reason": "Operator confirmed the trial"}
MASTER = {"x-agenticledger-api-key": "master-key"}


def _ask(c, **kwargs):
    response = c.post(CHAT, json=BODY, **kwargs)
    assert response.status_code == 403 and response.json()["error"]["type"] == "approval_required"
    return response.headers[HEADER]


def test_config_and_validation(tmp_path):
    path = tmp_path / "agenticledger.toml"
    path.write_text('[governance]\nshared_budgets=true\n[[governance.rules]]\nname="Block"\neffect="deny"')
    config = _file_values(path)["AGENTICLEDGER_GOVERNANCE"]
    assert Governance(config, True, "block").shared
    for bad in (dict(shared_budgets="true"), dict(approval_minutes=0), dict(team="alpha"),
                dict(rules=[RULE, RULE]), dict(rules=[dict(RULE, effect="allow")]),
                dict(rules=[dict(RULE, toolz=True)]), dict(rules=[dict(RULE, min_estimate_usd=-1)])):
        with pytest.raises(ValueError):
            Governance(bad, True, "block")
    with pytest.raises(ValueError):
        Governance(CONFIG, False, "block")
    with pytest.raises(ValueError):
        Governance(SHARED, True, "warn")


def test_governed_requests_require_a_json_object(proxy):
    c = proxy(handler=_ok, governance_config=CONFIG)
    for body in (b"", b"[1]", b"broken"):
        assert c.post(CHAT, content=body).status_code == 400
    assert not c.upstream.requests


def test_approval_bound_to_content_credentials_and_attribution(proxy):
    c = proxy(handler=_ok, governance_config=CONFIG)
    headers = {"authorization": "Bearer private", "x-agenticledger-session-id": "alpha"}
    ref = _ask(c, headers=headers)
    retry = {**headers, HEADER: ref}
    assert c.post(CHAT, headers=retry, json=BODY).status_code == 403
    assert c.post(DECISIONS + ref, json=dict(DECISION, reason="")).status_code == 400
    assert c.post(DECISIONS + ref, json=DECISION).is_success
    assert c.post(DECISIONS + ref, json=DECISION).status_code == 409
    assert c.post(CHAT, headers=retry, json=dict(BODY, max_tokens=15)).status_code == 403
    for change in ({"authorization": "Bearer other"}, {"x-agenticledger-session-id": "beta"}):
        assert c.post(CHAT, headers={**retry, **change}, json=BODY).status_code == 403
    assert not c.upstream.requests
    assert c.post(CHAT, headers=retry, json=BODY).is_success
    assert HEADER not in c.upstream.last_request.headers
    assert c.post(CHAT, headers=retry, json=BODY).status_code == 403
    assert len(c.upstream.requests) == 1
    report = c.get(API)
    assert report.json()["approvals"][0]["status"] == "used"
    assert report.headers["cache-control"] == "no-store"
    for value in ("Bearer private", "count to three", "fingerprint"):
        assert value not in report.text + c.get("/api/audit").text
    counts = c.get(API + "/report?days=1").json()
    assert counts["total"] == sum(item["events"] for item in counts["rows"])
    assert {item["action"] for item in counts["rows"]} >= {"approval_requested", "approval_approved", "approval_used"}
    assert c.get(API + "/report?days=91").status_code == 400
    assert c.get("/api/audit/verify").json()["ok"]


def test_rejection_redacts_reason_and_requires_fleet_admin(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    c = proxy(handler=_ok, governance_config=CONFIG, redactor=Redactor(["email"]))
    ref = _ask(c)
    token = c.post("/api/tokens", headers=MASTER, json={"role": "editor", "name": "operator"}).json()["token"]
    editor = {"x-agenticledger-api-key": token}
    assert c.get(API, headers=editor).status_code == 403
    assert c.get(API + "/report", headers=editor).status_code == 403
    assert c.post(DECISIONS + ref, headers=editor, json=DECISION).status_code == 403
    assert c.post(DECISIONS + ref, headers=MASTER, json=dict(decision="rejected", reason="a@example.com")).is_success
    row = c.get(API, headers=MASTER).json()["approvals"][0]
    assert row["status"] == "rejected" and "example.com" not in row["reason"]
    assert c.post(CHAT, headers={HEADER: ref}, json=BODY).status_code == 403
    assert not c.upstream.requests


def test_denial_wins_on_fallback_tool_and_environment(proxy):
    rule = dict(RULE, name="Production tool", effect="deny", tools=True, environment="prod*", agent_name="desk*")
    gateway = dict(routes=[dict(provider="openai", model="alias", targets={"gpt-4o-mini": 1}, fallbacks=["gpt-4o"])])
    c = proxy(handler=_ok, governance_config=dict(rules=[RULE, rule]), gateway_config=gateway)
    body = dict(BODY, model="alias", tools=[{"type": "function"}])
    headers = {"x-agenticledger-agent-name": "DeskBot", "x-agenticledger-environment": "production"}
    response = c.post(CHAT, headers=headers, json=body)
    assert response.json()["error"]["type"] == "policy_denied"
    assert c.get(API).json()["approvals"] == []
    assert c.post(CHAT, json=body).json()["error"]["type"] == "approval_required"
    assert not c.upstream.requests


def test_approval_cannot_be_consumed_without_audit(proxy, monkeypatch):
    c = proxy(handler=_ok, governance_config=CONFIG)
    ref = _ask(c)
    assert c.post(DECISIONS + ref, json=DECISION).is_success

    def fail(*args):
        raise RuntimeError("test write failure")

    with monkeypatch.context() as patch:
        patch.setattr("agenticledger.proxy.governance_store.row_hash", fail)
        assert c.post(CHAT, headers={HEADER: ref}, json=BODY).status_code == 503
        assert not c.upstream.requests
    assert c.post(CHAT, headers={HEADER: ref}, json=BODY).is_success


def test_expiry_blocks_retry(proxy, monkeypatch):
    c = proxy(handler=_ok, governance_config=CONFIG)
    ref = _ask(c)
    assert c.post(DECISIONS + ref, json=DECISION).is_success
    future = time.time() + 3600
    monkeypatch.setattr(time, "time", lambda: future)
    assert c.post(CHAT, json=BODY, headers={HEADER: ref}).status_code == 403
    assert not c.upstream.requests


@pytest.mark.parametrize("kind", ["daily", "agent", "user", "session", "run", "team"])
def test_shared_budget_compares_incoming_estimate_and_hides_scope_values(proxy, kind, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    limit = _estimate() / 2
    config = {} if kind in ("run", "team") else {"budget_" + kind: limit}
    c = proxy(handler=_ok, governance_config=SHARED, **config)
    headers = {"x-agenticledger-agent-name": "desk", "x-agenticledger-user-id": "sam",
               "x-agenticledger-session-id": "session", "x-agenticledger-run-id": "run"}
    if kind == "run":
        assert c.put("/api/labels/run/run", headers=MASTER, json={"budget_usd": limit}).is_success
    if kind == "team":
        card = c.post("/api/tokens", headers=MASTER, json=dict(name="team", role="ingest", budget_daily=limit))
        headers["x-agenticledger-ingest-key"] = card.json()["token"]
    response = c.post(CHAT, headers=headers, json=BODY)
    assert response.status_code == 429 and kind in response.text
    assert not c.upstream.requests


def test_shared_mode_fails_closed_on_unpriced_or_unavailable_store(proxy, monkeypatch):
    c = proxy(handler=_ok, budget_daily=1, governance_config=SHARED)
    assert c.post(CHAT, json=dict(BODY, model="unpriced-private")).status_code == 429

    async def fail(*args):
        raise RuntimeError

    monkeypatch.setattr(c.app.state.store, "reserve_budget", fail)
    assert c.post(CHAT, json=BODY).status_code == 503
    assert not c.upstream.requests


@pytest.mark.parametrize("async_capture", [True, False])
def test_stream_settles_in_daily_snapshot(proxy, async_capture):
    def stream(request):
        return httpx.Response(200, content=openai_sse(), headers={"content-type": "text/event-stream"})

    c = proxy(handler=stream, async_capture=async_capture, governance_config=SHARED, budget_daily=1)
    assert c.post(CHAT, json=dict(BODY, stream=True)).status_code == 200
    for _ in range(100):
        daily = c.get(API).json()["daily"]
        if daily["spent"] > 0:
            break
        time.sleep(.02)
    assert daily["cap"] == 1 and daily["held"] == 0 and daily["spent"] > 0


@pytest.mark.asyncio
async def test_abandoned_reservation_expires(store, monkeypatch):
    limits = [("session", "alpha", 1)]
    assert await store.reserve_budget(limits, "first", 1) == (None, True)
    assert await store.reserve_budget(limits, "second", 1) == ("session", False)
    future = time.time() + 901
    monkeypatch.setattr(time, "time", lambda: future)
    assert await store.reserve_budget(limits, "second", 1) == (None, True)


@pytest.mark.asyncio
async def test_two_workers_compete_for_budget_and_chain(tmp_path, store):
    dsn = _default_test_dsn(reset=False) if hasattr(store, "_pool") else f"sqlite:///{tmp_path}/workers.db"
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def hold(request):
        sent.append(request)
        entered.set()
        await release.wait()
        return httpx.Response(200, json=openai_response(prompt_tokens=100, completion_tokens=8))

    async with AsyncExitStack() as stack:
        clients = []
        for _ in range(2):
            app = create_app(UPSTREAM_URL, dsn, budget_daily=_estimate(), budget_session=100,
                             governance_config=SHARED, audit_hmac_key="same-key")
            await stack.enter_async_context(app.router.lifespan_context(app))
            await app.state.client.aclose()
            app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(hold), base_url=UPSTREAM_URL)
            clients.append(await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")))
        tasks = [asyncio.create_task(clients[i % 2].post(CHAT, json=BODY)) for i in range(8)]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            done, _ = await asyncio.wait(tasks, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert done
            for _ in range(150):
                if sum(t.done() for t in tasks) == 7:
                    break
                await asyncio.sleep(.02)
            assert len(sent) == 1
        finally:
            release.set()
        results = await asyncio.gather(*tasks)
        assert sum(r.status_code == 429 for r in results) == 7
        check = (await clients[0].get("/api/audit/verify")).json()
        assert check["ok"] and check["keyed"] and check["checked"] == 7
        assert (await clients[1].post(CHAT, json=BODY)).status_code == 429


@pytest.mark.asyncio
async def test_one_approval_cannot_authorize_two_workers(tmp_path, store):
    dsn = _default_test_dsn(reset=False) if hasattr(store, "_pool") else f"sqlite:///{tmp_path}/workers.db"
    async with AsyncExitStack() as stack:
        clients = []
        for _ in range(2):
            app = create_app(UPSTREAM_URL, dsn, governance_config=CONFIG)
            await stack.enter_async_context(app.router.lifespan_context(app))
            await app.state.client.aclose()
            app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(_ok), base_url=UPSTREAM_URL)
            clients.append(await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")))
        first = await clients[0].post(CHAT, json=BODY)
        ref = first.headers[HEADER]
        decisions = await asyncio.gather(*(c.post(DECISIONS + ref, json=DECISION) for c in clients))
        assert sorted(r.status_code for r in decisions) == [200, 409]
        results = await asyncio.gather(*(c.post(CHAT, headers={HEADER: ref}, json=BODY) for c in clients))
        assert sorted(r.status_code for r in results) == [200, 403]
        check = (await clients[1].get("/api/audit/verify")).json()
        assert check["ok"] and check["checked"] == 3
