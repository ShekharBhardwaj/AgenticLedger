"""Per-deployment administration and optional, retention-independent usage accounting."""
import datetime as dt
import hmac
import json
import re

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .auth import ROLE_ADMIN

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS billing_months (
        month TEXT PRIMARY KEY, account TEXT NOT NULL, plan TEXT NOT NULL,
        base_cents BIGINT NOT NULL, included BIGINT NOT NULL, per_thousand_cents BIGINT NOT NULL,
        requests BIGINT NOT NULL)""",
)
METER = """INSERT INTO billing_months(month,account,plan,base_cents,included,per_thousand_cents,requests)
           VALUES (?,?,?,?,?,?,?) ON CONFLICT(month) DO UPDATE SET requests=billing_months.requests+excluded.requests"""
_PRIVATE = {"Cache-Control": "no-store"}
_FIELDS = ("account", "plan", "base_cents", "included", "per_thousand_cents")


def month_now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")


def validate(config):
    if isinstance(config, str):
        config = json.loads(config)
    if not isinstance(config, dict) or set(config) != set(_FIELDS):
        raise ValueError("Supply account, plan, base_cents, included and per_thousand_cents.")
    values = tuple(config[k] for k in _FIELDS)
    if any(not isinstance(v, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,62}", v) for v in values[:2]):
        raise ValueError("Invalid billing account or plan.")
    if any(type(v) is not int or not 0 <= v <= 10**12 for v in values[2:]):
        raise ValueError("Use nonnegative integer allowances and prices in cents.")
    return values


def signature(document, key):
    data = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return hmac.digest(key.encode(), b"ledger-statement-v1\0" + data, "sha256").hex()


def statement(row, key):
    excess = max(0, row["requests"] - row["included"])
    charge = (excess * row["per_thousand_cents"] + 500) // 1000
    document = dict(row, currency="USD", excess=excess, overage_cents=charge,
                    total_cents=row["base_cents"] + charge, provisional=row["month"] >= month_now())
    return dict(document=document, hmac_sha256=signature(document, key))


class Platform:
    def __init__(self, config, key, checks):
        self.plan = validate(config) if config is not None else None
        self.key = key
        self.checks = checks
        if self.plan and (not all(checks[k] for k in ("dashboard", "ingest", "audit"))
                          or not key or len(key.encode()) < 32):
            raise ValueError("Billing requires dashboard and ingest authentication, audit and a 32-byte signing key.")

    def meter(self, count):
        return (month_now(), *self.plan, count)

    async def start(self, store):
        if not self.plan:
            return
        # Serialize the first binding even when two workers boot an empty
        # database together. The account applies across all calendar months.
        query = "SELECT 1 FROM billing_months WHERE account<>? LIMIT 1"
        account = self.plan[0]
        message = "This ledger belongs to a different billing account."
        if hasattr(store, "_pool"):
            from .dataset_store import _sql
            async with store._pool.acquire() as conn, conn.transaction():
                await conn.execute("LOCK TABLE billing_months IN SHARE ROW EXCLUSIVE MODE")
                if await conn.fetchval(_sql(query), account):
                    raise ValueError(message)
                await conn.execute(_sql(METER), *self.meter(0))
        else:
            def bind(conn):
                if conn.execute(query, (account,)).fetchone():
                    raise ValueError(message)
                conn.execute(METER, self.meter(0))
            await store._atomic(bind)

    def install(self, app, require, audit):
        async def admin(request):
            actor = await require(request, ROLE_ADMIN)
            if actor.projects is not None:
                raise HTTPException(403, "Platform administration requires fleet access.")
            return actor

        async def months():
            rows = await app.state.store._dataset_read("SELECT * FROM billing_months ORDER BY month DESC", [])
            if not any(row["month"] == month_now() for row in rows):
                await self.start(app.state.store)
                rows = await app.state.store._dataset_read("SELECT * FROM billing_months ORDER BY month DESC", [])
            return rows

        @app.get("/api/platform")
        async def overview(request: Request):
            await admin(request)
            store = app.state.store
            first = await store._dataset_read("SELECT 1 FROM llm_calls WHERE status_code=200 LIMIT 1", [])
            data = dict(checks=dict(self.checks, first_capture=bool(first)),
                        deployment="tenant" if app.state.leader else "standalone",
                        storage="PostgreSQL" if hasattr(store, "_pool") else "SQLite",
                        stopped=bool(app.state.calls_stopped), months=[])
            if self.plan:
                rows = await months()
                data["months"] = [row["month"] for row in rows]
                current = month_now()
                row = next((r for r in rows if r["month"] == current), None)
                if row is None:
                    raise HTTPException(503, "Billing month changed. Refresh the statement.")
                data["current"] = statement(row, self.key)["document"]
            return JSONResponse(data, headers=_PRIVATE)

        @app.get("/api/platform/statements/{month}")
        async def download(month: str, request: Request):
            actor = await admin(request)
            if self.plan:
                for row in await months():
                    if row["month"] == month:
                        await audit(actor, request, "usage_statement", month, required=True)
                        return JSONResponse(statement(row, self.key), headers={
                            **_PRIVATE, "Content-Disposition": f'attachment; filename="usage-{month}.json"'})
            raise HTTPException(404, "Statement unavailable.")
