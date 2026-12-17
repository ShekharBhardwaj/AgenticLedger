"""One active proxy per tenant database. Standbys run only the election loop."""
import asyncio
import json
import logging
import re
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

import httpx2 as httpx
from starlette.responses import JSONResponse
from starlette.routing import Router

logger = logging.getLogger(__name__)
# PostgreSQL session locks belong to one backend in one database. Never run
# this connection through transaction pooling. No lease based on local clocks.
_ELECT = "SELECT pg_try_advisory_lock(9764, 1)"
_OWNER = """SELECT current_database()=$1 AND NOT pg_is_in_recovery() AND EXISTS (
    SELECT 1 FROM pg_locks WHERE locktype='advisory' AND granted
    AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
    AND classid=9764 AND objid=1 AND objsubid=2 AND pid=$2)"""


def database_name(tenant):
    if not isinstance(tenant, str) or not re.fullmatch("[a-z][a-z0-9-]{0,39}", tenant) or tenant.endswith("-"):
        raise ValueError("Use a tenant slug of 1–40 lowercase letters, digits or internal hyphens.")
    return "agenticledger_" + tenant.replace("-", "_")


def serve(tenant=None, **options):
    from .app import _secret_env, create_app
    from .governance import Governance

    if tenant is None:
        return create_app(**options)
    keys = [_secret_env("AGENTICLEDGER_API_KEY"), _secret_env("AGENTICLEDGER_INGEST_KEY"),
            options.get("audit_hmac_key")]
    if any(not key or not key.strip() for key in keys) or len(set(keys)) != 3:
        raise ValueError("Tenant mode requires distinct API, ingest and audit HMAC keys.")
    if options.get("async_capture"):
        raise ValueError("Tenant mode requires synchronous capture.")
    config = options.get("governance_config")
    if isinstance(config, str):
        config = json.loads(config)
    if config is None:
        config = {}
    if not isinstance(config, dict) or config.get("shared_budgets", True) is not True:
        raise ValueError("Tenant mode requires shared budgets.")
    config = dict(config, shared_budgets=True)
    Governance(config, options.get("audit_enabled", True), options.get("budget_action", "block"))
    options.update(governance_config=config, audit_strict=True)
    return TenantCluster(tenant, options["dsn"], lambda leader: create_app(**options, leader=leader))


class Leadership:
    """A fresh object for each promotion. A lost term can never become valid again."""

    def __init__(self, connection, database):
        self.connection = connection
        self.database = database
        self.pid = connection.get_server_pid()
        self.lost = asyncio.Event()
        self.lock = asyncio.Lock()
        connection.add_termination_listener(lambda _: self.lost.set())

    async def check_connection(self, conn):
        # Also used on pool checkout. Fence the old process after a disconnect,
        # including background jobs that were asleep when leadership changed.
        if self.lost.is_set() or not await conn.fetchval(_OWNER, self.database, self.pid, timeout=3):
            self.lost.set()
            raise ConnectionError("Inactive tenant replica")

    async def valid(self):
        if self.lost.is_set():
            return False
        async with self.lock:
            try:
                await self.check_connection(self.connection)
            except Exception:
                self.lost.set()
                return False
            return not self.lost.is_set()

    async def before_dispatch(self, request):
        if not await self.valid():
            raise httpx.ConnectError("Replica lost leadership", request=request)


class TenantCluster:
    """ASGI entry point. Only the lock owner initializes a store and workers."""

    def __init__(self, tenant, dsn, factory, interval=1.0):
        self.database = database_name(tenant)
        url = urlsplit(dsn)
        if url.scheme not in ("postgresql", "postgres") or url.path != "/" + self.database:
            raise ValueError("Tenant mode requires its own PostgreSQL database named " + self.database)
        self.dsn = dsn
        self.factory = factory
        self.interval = interval
        self._standby = None
        self.active = None
        self.leader = None
        self.requests = set()
        self.router = Router(lifespan=self.lifespan)

    @asynccontextmanager
    async def lifespan(self, app):
        stopping = asyncio.Event()
        # Surface configuration errors immediately on the initial connection.
        await self._elect()
        monitor = asyncio.create_task(self._monitor(stopping))
        try:
            yield
        finally:
            stopping.set()
            await monitor

    async def _elect(self):
        import asyncpg

        async with AsyncExitStack() as stack:
            conn, self._standby = self._standby, None
            if conn is None or conn.is_closed():
                conn = await asyncpg.connect(self.dsn, timeout=5, command_timeout=5)
            stack.push_async_callback(conn.close, timeout=3)
            if await conn.fetchval("SELECT current_database()") != self.database:
                raise ValueError("Connected database does not match tenant")
            if await conn.fetchval("SELECT pg_is_in_recovery()"):
                return
            if not await conn.fetchval(_ELECT):
                # Keep one session per standby instead of reconnecting every second.
                self._standby = conn
                stack.pop_all()
                return
            leader = Leadership(conn, self.database)
            app = self.factory(leader)
            try:
                await stack.enter_async_context(app.router.lifespan_context(app))
            except BaseException:
                # A failed startup has no lifespan exit to close its pool.
                store = getattr(app.state, "store", None)
                if store:
                    await store.close()
                raise
            if not await leader.valid():
                return
            self._stack = stack.pop_all()
            self.active, self.leader = app, leader
            logger.info("Tenant replica is active")

    async def _demote(self):
        if self.active is None:
            return
        self.active = self.leader = None
        pending = tuple(self.requests)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        # On a clean shutdown, retain the lock until workers have drained.
        await self._stack.aclose()

    async def _monitor(self, stopping):
        try:
            while not stopping.is_set():
                try:
                    await asyncio.wait_for(stopping.wait(), self.interval)
                    break
                except asyncio.TimeoutError:
                    pass
                try:
                    if self.leader is None:
                        await self._elect()
                    elif not await self.leader.valid():
                        await self._demote()
                except Exception as exc:
                    logger.warning("Tenant replica unavailable (%s)", type(exc).__name__)
        finally:
            if self._standby:
                await self._standby.close(timeout=3)
                self._standby = None
            await self._demote()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.router(scope, receive, send)
        app, leader = self.active, self.leader
        http = scope["type"] == "http"
        if http and scope["path"] == "/health" and scope["method"] == "GET":
            if leader and not leader.lost.is_set():
                return await app(scope, receive, send)
            return await JSONResponse({"status": "ok", "role": "standby"})(scope, receive, send)
        if not leader or not await leader.valid() or leader is not self.leader:
            if not http:
                return await send({"type": "websocket.close", "code": 1013})
            response = JSONResponse({"status": "unavailable", "role": "standby"}, status_code=503,
                                    headers={"Retry-After": "2", "Cache-Control": "no-store"})
            return await response(scope, receive, send)
        task = asyncio.current_task()
        self.requests.add(task)
        try:
            await app(scope, receive, send)
        finally:
            self.requests.discard(task)
