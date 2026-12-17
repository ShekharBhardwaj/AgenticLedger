"""Tenant admission and failover. Use only the disposable full-suite database."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

import httpx2 as httpx
import pytest

from agenticledger.proxy.cluster import database_name, serve
from agenticledger.proxy.kubernetes import manifest
from agenticledger.proxy.ratelimit import RateLimitConfig, RateLimiter

from .conftest import _FULL_PG_DSN, UPSTREAM_URL, _drop_all_pg_tables
from .test_budget_reservation import BODY, _ok

CHAT = "/v1/chat/completions"
ADMIN = {"x-agenticledger-api-key": "test-admin"}
INGEST = {"x-agenticledger-ingest-key": "test-ingest"}
PG = pytest.mark.skipif(not _FULL_PG_DSN, reason="requires the disposable full-suite PostgreSQL store")


@pytest.fixture
def options(monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "test-admin")
    monkeypatch.setenv("AGENTICLEDGER_INGEST_KEY", "test-ingest")
    return dict(upstream_url=UPSTREAM_URL, audit_hmac_key="test-audit",
                dsn=_FULL_PG_DSN or "postgresql://localhost/agenticledger_test")


@pytest.mark.parametrize("invalid", ["", "other/db", "A", "a_", "a-", "a" * 41, "0"])
def test_tenant_name_is_unambiguous(invalid):
    assert database_name("support-west") == "agenticledger_support_west"
    with pytest.raises(ValueError):
        database_name(invalid)


def test_manifests_isolate_endpoints_credentials_and_traffic():
    with pytest.raises(ValueError):
        manifest("a", "example.invalid/ledger:latest")
    for slug in ("a", "b"):
        items = manifest(slug, "example.invalid/ledger@sha256:" + "a" * 64)["items"]
        namespace, policy, service, pdb, replicas = items
        assert namespace["metadata"]["name"] == "ledger-" + slug
        assert all(r["metadata"]["namespace"] == "ledger-" + slug for r in items[1:])
        assert policy["spec"]["ingress"][0]["from"] == [{"podSelector": {}}]
        assert service["spec"]["type"] == "ClusterIP"
        assert pdb["spec"]["minAvailable"] == 1
        assert replicas["spec"]["replicas"] == 2
        template = replicas["spec"]["template"]
        assert service["spec"]["selector"] == template["metadata"]["labels"]
        assert not template["spec"]["automountServiceAccountToken"]
        container, = template["spec"]["containers"]
        assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
        assert container["livenessProbe"]["httpGet"]["path"] == "/health"
        env = {var["name"]: var for var in container["env"]}
        assert env["AGENTICLEDGER_TENANT"]["value"] == slug
        for key in ("API_KEY", "INGEST_KEY", "DSN", "AUDIT_HMAC_KEY"):
            assert env["AGENTICLEDGER_" + key]["valueFrom"]["secretKeyRef"]["key"] == key


def test_require_tenant_database_and_closed_access(options, monkeypatch):
    for change in (dict(dsn="sqlite:///:memory:"), dict(dsn="postgresql://localhost/agenticledger_other"),
                   dict(async_capture=True), dict(audit_enabled=False), dict(audit_hmac_key="test-admin"),
                   dict(governance_config={"shared_budgets": False}), dict(budget_action="warn")):
        with pytest.raises(ValueError):
            serve("test", **{**options, **change})
    monkeypatch.delenv("AGENTICLEDGER_API_KEY")
    with pytest.raises(ValueError):
        serve("test", **options)


@asynccontextmanager
async def _node(options):
    database = urlsplit(options["dsn"]).path.lstrip("/")
    if not database.startswith("agenticledger_"):
        pytest.skip("cluster tests require a dedicated agenticledger_<tenant> database")
    node = serve(database.removeprefix("agenticledger_").replace("_", "-"), **options)
    node.interval = .05
    async with (
        node.router.lifespan_context(node),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=node), base_url="http://test") as client,
    ):
        yield node, client


async def _ready(node, client):
    for _ in range(100):
        if (await client.get("/readyz")).is_success:
            original = node.active.state.client
            node.active.state.client = httpx.AsyncClient(
                transport=httpx.MockTransport(_ok), base_url=UPSTREAM_URL, event_hooks=original.event_hooks)
            await original.aclose()
            return
        await asyncio.sleep(.05)
    pytest.fail("standby failed to promote")


@PG
@pytest.mark.asyncio
async def test_handoff_restores_stop_approval_and_budget(options):
    await _drop_all_pg_tables()
    options.update(budget_daily=1, governance_config={"rules": [{"name": "Review", "effect": "approve"}]})
    async with AsyncExitStack() as stack:
        first = AsyncExitStack()
        async with first:
            a, primary = await first.enter_async_context(_node(options))
            b, secondary = await stack.enter_async_context(_node(options))
            await _ready(a, primary)
            assert (await secondary.get("/health")).json()["role"] == "standby"
            assert (await secondary.get("/readyz")).status_code == 503
            assert (await secondary.post(CHAT, headers=INGEST, json=BODY)).status_code == 503
            assert (await secondary.get("/api/audit", headers=ADMIN)).status_code == 503
            assert (await primary.get("/api/audit")).status_code == 401
            assert (await primary.put("/api/config", headers=ADMIN, json={})).status_code == 409
            assert (await primary.post("/api/restart", headers=ADMIN)).status_code == 409
            assert (await primary.post(CHAT, json=BODY)).status_code == 401
            blocked = await primary.post(CHAT, headers=INGEST, json=BODY)
            key = "x-agenticledger-approval-id"
            ref = blocked.headers[key]
            assert (await primary.post("/api/governance/approvals/" + ref, headers=ADMIN,
                                       json={"decision": "approved", "reason": "receipt checked"})).is_success
            assert (await primary.post("/api/stop", headers=ADMIN)).is_success
        await _ready(b, secondary)
        assert (await secondary.get("/api/stop", headers=ADMIN)).json()["calls_stopped"]
        retry = {**INGEST, key: ref}
        assert (await secondary.post(CHAT, headers=retry, json=BODY)).json()["error"]["type"] == "calls_stopped"
        assert (await secondary.delete("/api/stop", headers=ADMIN)).is_success
        assert (await secondary.post(CHAT, headers=retry, json=BODY)).is_success
        assert (await secondary.post(CHAT, headers=retry, json=BODY)).status_code == 403
        assert (await secondary.get("/api/governance", headers=ADMIN)).json()["daily"]["spent"] > 0
        check = (await secondary.get("/api/audit/verify", headers=ADMIN)).json()
        assert check["ok"] and check["keyed"]


@PG
@pytest.mark.asyncio
async def test_connection_loss_fences_old_leader_and_preserves_rate_window(options):
    await _drop_all_pg_tables()
    options.update(rate_limit_config=RateLimitConfig(session_rpm=1))
    async with _node(options) as (a, primary), _node(options) as (b, secondary):
        await _ready(a, primary)
        assert (await primary.post(CHAT, headers=INGEST, json=BODY)).is_success
        a.interval = 1
        former = a.leader
        former.connection.terminate()
        assert (await primary.post(CHAT, headers=INGEST, json=BODY)).status_code == 503
        await _ready(b, secondary)
        assert not await former.valid()
        with pytest.raises(httpx.ConnectError):
            await former.before_dispatch(httpx.Request("POST", UPSTREAM_URL))
        response = await secondary.post(CHAT, headers=INGEST, json=BODY)
        assert response.status_code == 429 and response.json()["error"]["type"] == "rate_limit_exceeded"
        assert (await secondary.post(CHAT, headers={**INGEST, "x-agenticledger-session-id": "new"}, json=BODY)).is_success
        assert (await primary.get("/readyz")).status_code == 503


@PG
@pytest.mark.asyncio
async def test_loop_guard_survives_handoff_and_lift_and_follows_erasure(options):
    await _drop_all_pg_tables()
    options.update(loop_action="block", loop_max_steps=2, capture_level="metadata")
    headers = {**INGEST, "x-agenticledger-session-id": "desk"}
    async with _node(options) as (a, primary):
        await _ready(a, primary)
        assert (await primary.post(CHAT, headers=headers, json=BODY)).is_success
        payload = await a.active.state.store._pool.fetchval("SELECT payload FROM loop_checkpoints")
        assert payload and "count to three" not in payload
    async with _node(options) as (b, secondary):
        await _ready(b, secondary)
        assert (await secondary.post(CHAT, headers=headers, json=BODY)).is_success
    async with _node(options) as (c, third):
        await _ready(c, third)
        assert (await third.post(CHAT, headers=headers, json=BODY)).json()["error"]["type"] == "loop_detected"
        assert (await third.delete("/api/sessions/desk/loop-block", headers=ADMIN)).json()["lifted"]
    async with _node(options) as (d, fourth):
        await _ready(d, fourth)
        assert (await fourth.post(CHAT, headers=headers, json=BODY)).is_success
        await d.active.state.store.delete_sessions(["desk"])
        assert not await d.active.state.store.load_checkpoints(1)


@PG
@pytest.mark.asyncio
async def test_concurrent_rate_checks_are_atomic_and_expire(options):
    await _drop_all_pg_tables()
    async with _node(options) as (a, _):
        pool = a.active.state.store._pool
        rate = RateLimiter(RateLimitConfig(global_rpm=2, user_rpm=1, agent_rpm=2, session_rpm=2))
        results = await asyncio.gather(*(rate.check_shared(pool, "desk", "agent", "sam") for _ in range(8)))
        assert results.count(None) == 1
        assert await rate.check_shared(pool, "desk", "agent", "lim") is None
        assert await rate.check_shared(pool, "other", "agent", "new")
        await pool.execute("UPDATE rate_events SET at_time=at_time-interval '61 seconds'")
        assert await rate.check_shared(pool, "desk", "agent", "sam") is None


@PG
@pytest.mark.asyncio
async def test_takeover_recovers_run_stop_from_an_untagged_followup(options):
    await _drop_all_pg_tables()
    headers = {**INGEST, "x-agenticledger-session-id": "desk"}
    async with _node(options) as (a, primary):
        await _ready(a, primary)
        explicit = {**headers, "x-agenticledger-run-id": "order"}
        assert (await primary.post(CHAT, headers=explicit, json=BODY)).is_success
        assert (await primary.post("/api/runs/order/stop", headers=ADMIN)).is_success
    async with _node(options) as (b, secondary):
        await _ready(b, secondary)
        blocked = await secondary.post(CHAT, headers=headers, json=BODY)
        assert blocked.json()["error"]["type"] == "run_stopped"
        assert (await secondary.delete("/api/runs/order/stop", headers=ADMIN)).is_success
        assert (await secondary.post(CHAT, headers=headers, json=BODY)).is_success


@PG
@pytest.mark.asyncio
async def test_rate_failure_refuses_dispatch_and_standby_denies_websockets(options, monkeypatch):
    await _drop_all_pg_tables()

    async def fail(*args):
        raise RuntimeError

    async with _node(options) as (a, primary), _node(options) as (b, _):
        await _ready(a, primary)
        monkeypatch.setattr(RateLimiter, "check_shared", fail)
        response = await primary.post(CHAT, headers=INGEST, json=BODY)
        assert response.status_code == 503 and response.json()["error"]["type"] == "rate_unavailable"
        messages = []

        async def send(message):
            messages.append(message)

        await b({"type": "websocket", "path": "/ws"}, None, send)
        assert messages == [{"type": "websocket.close", "code": 1013}]


def test_billing_account_bound_to_tenant(options):
    from .test_platform import PLAN
    with pytest.raises(ValueError, match="billing account"):
        serve("test", billing_config=PLAN, **options)


@PG
@pytest.mark.asyncio
async def test_failover_preserves_meter_inbox_and_idempotency(options, monkeypatch):
    from cryptography.fernet import Fernet

    from .test_agents import PEER, bearer
    from .test_platform import KEY, PLAN, verify

    await _drop_all_pg_tables()
    tenant = urlsplit(options["dsn"]).path.removeprefix("/agenticledger_").replace("_", "-")
    monkeypatch.setenv("AGENTICLEDGER_HANDOFF_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("AGENTICLEDGER_BILLING_KEY", KEY)
    options.update(billing_config=dict(PLAN, account=tenant),
                   agent_config={"identities": {"support": {"handoffs": ["billing"]},
                                                "billing": {"inbox": {"mode": "queue"}}}})
    async with AsyncExitStack() as fleet:
        async with _node(options) as (a, primary):
            b, secondary = await fleet.enter_async_context(_node(options))
            await _ready(a, primary)
            assert (await primary.post(CHAT, headers=INGEST, json=BODY)).is_success
            sender, receiver = [bearer((await primary.post(f"/api/agents/{name}/credentials", headers=ADMIN,
                                                           json={"hours": 1})).json())
                                for name in ("support", "billing")]
            sender["Idempotency-Key"] = "refund-17"
            body = {"message": "Please review order 17"}
            receipt = (await primary.post(PEER, headers=sender, json=body)).json()
            assert receipt["queued"]
        await _ready(b, secondary)
        assert (await secondary.post(PEER, headers=sender, json=body)).json() == receipt
        claim = "/agents/inbox/claim"
        delivery = (await secondary.post(claim, headers=receiver)).json()["delivery"]
        assert delivery["message"] == body["message"] and delivery["id"] == receipt["id"]
        assert (await secondary.post("/agents/inbox/" + delivery["id"] + "/ack", headers=receiver,
                                     json={"lease": delivery["lease"]})).is_success
        assert (await secondary.post(claim, headers=receiver)).json()["delivery"] is None
        assert (await secondary.post(CHAT, headers=INGEST, json=BODY)).is_success
        current = (await secondary.get("/api/platform", headers=ADMIN)).json()["current"]
        assert current["account"] == tenant and current["requests"] == 2
        signed = (await secondary.get("/api/platform/statements/" + current["month"], headers=ADMIN)).json()
        assert verify(signed, KEY) and signed["document"] == current
        assert (await secondary.get("/api/audit/verify", headers=ADMIN)).json()["ok"]
