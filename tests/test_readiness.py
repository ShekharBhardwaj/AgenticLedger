"""Production failure paths and graceful shutdown contracts."""
import asyncio
import logging

import httpx2 as httpx
import pytest

from agenticledger.proxy import app as proxy_module
from agenticledger.proxy.app import _spawn_capture, create_app
from agenticledger.proxy.listeners import RequestLogFilter
from agenticledger.proxy.platform_admin import Platform
from agenticledger.proxy.redact import build_redactor

from .conftest import UPSTREAM_URL, openai_sse
from .test_agents import ADMIN
from .test_budget_reservation import BODY, _ok
from .test_platform import KEY, PLAN

CHAT = "/v1/chat/completions"


@pytest.mark.parametrize("options", [
    dict(budget_action="typo"), dict(budget_unpriced="typo"), dict(budget_status=200),
    dict(budget_session=float("nan")), dict(budget_daily=float("inf")), dict(budget_user=-1),
    dict(async_capture=True, capture_queue_max=0), dict(retention_days=-1), dict(retention_days=float("nan")),
    dict(retention_interval_seconds=0), dict(relay_max_bytes=-1),
])
def test_invalid_controls_refuse_startup(options):
    with pytest.raises(ValueError):
        create_app(UPSTREAM_URL, "sqlite:///:memory:", **options)


@pytest.mark.parametrize("mode", ["block", "both", "warn"])
def test_store_outage_during_admission(proxy, monkeypatch, mode):
    c = proxy(handler=_ok, budget_session=1, budget_daily=2, budget_action=mode)

    async def offline(*args):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(c.app.state.store, "get_period_cost", offline)
        result = c.post(CHAT, json=BODY)
    if mode == "warn":
        assert result.is_success
    else:
        assert result.status_code == 503 and result.json()["error"]["type"] == "budget_unavailable"
        assert not c.upstream.requests
    assert c.app.state.reservations.empty()
    assert c.post(CHAT, json=BODY).is_success


def test_run_ceiling_needs_verifiable_spend_and_price(proxy, monkeypatch):
    c = proxy(handler=_ok, budget_unpriced="refuse")
    headers = {"x-agenticledger-run-id": "sample"}
    assert c.post(CHAT, headers=headers, json=BODY).is_success
    assert c.put("/api/labels/run/sample", json={"budget_usd": True}).status_code == 400

    async def offline(*args):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(c.app.state.store, "get_run_recent_cost", offline)
        assert c.put("/api/labels/run/sample", json={"budget_usd": 1}).is_success
        assert c.post(CHAT, headers=headers, json=BODY).status_code == 503
    assert c.post(CHAT, headers=headers, json=dict(BODY, model="missing-price")).status_code == 429
    assert len(c.upstream.requests) == 1
    assert c.post(CHAT, headers=headers, json=BODY).is_success


def test_stalled_store_probe_is_bounded(proxy, monkeypatch):
    c = proxy()

    async def stalled():
        await asyncio.Event().wait()

    monkeypatch.setattr(c.app.state.store, "ping", stalled)
    monkeypatch.setattr(proxy_module, "_READY_TIMEOUT", 0.02)
    assert c.get("/readyz").status_code == 503
    assert c.get("/health").is_success


@pytest.mark.asyncio
async def test_conflicting_initial_accounts_are_serialized(store):
    checks = dict(dashboard=True, ingest=True, audit=True)
    plans = [Platform(dict(PLAN, account=account), KEY, checks) for account in ("north", "south")]
    results = await asyncio.gather(*(p.start(store) for p in plans), return_exceptions=True)
    assert results.count(None) == 1
    assert sum(isinstance(r, ValueError) for r in results) == 1
    winner = plans[results.index(None)]
    rows = await store._dataset_read("SELECT account,requests FROM billing_months", [])
    assert rows == [{"account": winner.plan[0], "requests": 0}]


def test_warnings_meter_success_but_not_stream_errors(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    monkeypatch.setenv("AGENTICLEDGER_BILLING_KEY", KEY)
    monkeypatch.setenv("AGENTICLEDGER_INGEST_KEY", "ingest-secret")
    c = proxy(handler=_ok, billing_config=PLAN, budget_daily=0, budget_action="warn")
    h = {"x-agenticledger-ingest-key": "ingest-secret"}
    assert c.post(CHAT, headers=h, json=BODY).is_success
    assert c.get("/api/platform", headers=ADMIN).json()["current"]["requests"] == 1
    for data in (openai_sse(), b'data: {"error":{"message":"stream failed"}}\n\n'):
        c.upstream.set(httpx.Response(200, content=data, headers={"content-type": "text/event-stream"}))
        assert c.post(CHAT, headers=h, json=dict(BODY, stream=True)).is_success
        assert c.get("/api/platform", headers=ADMIN).json()["current"]["requests"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("async_capture", [True, False])
async def test_stream_tasks_drain_before_erase_and_shutdown(tmp_path, async_capture):
    app = create_app(UPSTREAM_URL, f"sqlite:///{tmp_path}/stream.db", async_capture=async_capture)
    settled = []

    async def finish(job):
        await asyncio.sleep(.03)
        await app.state.store.ping()
        settled.append(job)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            _spawn_capture(app, finish, "before-erase", "1")
            await client.delete("/api/users/absent")
            assert settled == ["before-erase"]
        _spawn_capture(app, finish, "before-shutdown", "2")
    assert settled == ["before-erase", "before-shutdown"]
    assert not app.state.capture_tasks


def test_oversized_relay_preserves_stream_and_marks_partial(proxy):
    data = openai_sse()
    assert len(data) > 256
    c = proxy(handler=httpx.Response(200, content=data, headers={"content-type": "text/event-stream"}),
              relay_max_bytes=256, budget_daily=5)
    assert c.post(CHAT, content=iter([b"x" * 128, b"x" * 129])).status_code == 413
    assert not c.upstream.requests
    headers = {"x-agenticledger-session-id": "large"}
    response = c.post(CHAT, json=dict(BODY, stream=True), headers=headers)
    assert response.content == data
    row, = c.get("/session/large").json()
    assert row["error_detail"].startswith("partial:") and row["cost_usd"] is None
    assert c.get("/readyz").json()["capture_truncated"] == 1
    assert "agenticledger_capture_truncated_total 1" in c.get("/metrics").text
    assert c.app.state.reservations.empty()


@pytest.mark.parametrize("spec,patterns", [("email,typo", ""), ("", '["["]'), ("", '"regex"')])
def test_broken_privacy_settings_stop_startup(spec, patterns):
    with pytest.raises(ValueError):
        build_redactor(spec, patterns)


def test_configured_keys_cannot_silently_disappear(tmp_path, monkeypatch):
    path = tmp_path / "secret"
    monkeypatch.delenv("AGENTICLEDGER_API_KEY", raising=False)
    monkeypatch.setenv("AGENTICLEDGER_API_KEY_FILE", str(path))
    for value in (None, "   "):
        if value is not None:
            path.write_text(value)
        with pytest.raises(ValueError, match="API_KEY_FILE"):
            create_app(UPSTREAM_URL, "sqlite:///:memory:")
    path.write_text("key")
    monkeypatch.setenv("AGENTICLEDGER_INGEST_KEY", "key")
    with pytest.raises(ValueError, match="distinct"):
        create_app(UPSTREAM_URL, "sqlite:///:memory:")


@pytest.mark.parametrize("channel,template,args", [
    ("uvicorn.error", '%s - "WebSocket %s" [accepted]', ("peer", "/ws?ticket=private")),
    ("uvicorn.access", '%s - "%s %s HTTP/%s" %d', ("peer", "GET", "/auth/callback?code=private", "1.1", 200)),
])
def test_log_query_privacy(channel, template, args):
    record = logging.LogRecord(channel, logging.INFO, "", 1, template, args, None)
    assert RequestLogFilter().filter(record)
    assert "private" not in record.getMessage()
    assert "peer" in record.getMessage()
