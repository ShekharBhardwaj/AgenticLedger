"""Fleet administration of one active gateway. Only routing rules are publishable."""
import asyncio
import hashlib
import json
import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .auth import ROLE_ADMIN

_INSERT = """INSERT INTO gateway_revisions
    (version,created,actor,routes,restored_from,rule_count)
    SELECT ?,?,?,?,?,? WHERE (SELECT COALESCE(MAX(version),0) FROM gateway_revisions)=?"""
_STALE = "Routing changed. Reload the gateway and review the latest version."
_HEADERS = {"Cache-Control": "no-store"}


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result


async def _read(request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send the routing plan as application/json.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 1024 * 1024:
            raise HTTPException(413, "Keep the routing plan under 1 MiB.")
        data.extend(chunk)
    try:
        body = json.loads(data, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise HTTPException(400, "Expected JSON without duplicate fields or model names.") from None
    if not isinstance(body, dict) or type(body.get("version")) is not int:
        raise HTTPException(400, "Include the current gateway version.")
    if set(body) not in ({"version", "routes"}, {"version", "restore"}):
        raise HTTPException(400, "Supply routes or a version to restore.")
    return body


class GatewayAdmin:
    def __init__(self, gateway, policy):
        self.gateway = gateway
        self.policy = policy
        self.baseline = [p.rule for p in gateway.pools]
        self.lock = asyncio.Lock()
        self.pending = set()
        self.version = 0
        self.startup_active = True

    def _compile(self, rules):
        return self.gateway.compile(rules, cache_configured=self.gateway.cache is not None)

    async def start(self, store):
        self.store = store
        rows = await store._dataset_read(
            "SELECT version,routes,restored_from FROM gateway_revisions ORDER BY version DESC LIMIT 1", [])
        if not rows and self.version:
            self.version = 0
            self.startup_active = True
            self.gateway.activate(self._compile(self.baseline))
        if rows:
            row = rows[0]
            self.version = row["version"]
            self.startup_active = row["restored_from"] == 0
            rules = self.baseline if self.startup_active else json.loads(row["routes"])
            self.gateway.activate(self._compile(rules))

    async def _prepare(self, body):
        if self.version != body["version"]:
            raise HTTPException(409, _STALE)
        restore = body.get("restore")
        if "routes" in body:
            rules = body["routes"]
        elif type(restore) is not int or not 0 <= restore <= self.version:
            raise HTTPException(400, "Choose a valid revision or 0 for startup settings.")
        elif restore == 0:
            rules = self.baseline
        else:
            rows = await self.store._dataset_read("SELECT routes FROM gateway_revisions WHERE version=?", [restore])
            if not rows:
                raise HTTPException(404, "Revision not found.")
            rules = json.loads(rows[0]["routes"])
        try:
            pools = self._compile(rules)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

        warnings = []
        for index, pool in enumerate(pools):
            rule = pool.rule
            model, provider = rule["model"], rule["provider"]
            modes = [rule["tools"]] if "tools" in rule else [True, False]
            # Matching is monotonic in body size. If a larger request is always
            # taken by an earlier rule, smaller requests also cannot get here.
            size = rule.get("max_bytes", float("inf"))
            if all(any(other.matches(provider, model, size, tools) for other in pools[:index]) for tools in modes):
                warnings.append(f"Rule {index + 1} is unreachable. Move it above the broader match.")
            for name in [model, *rule["targets"], *rule.get("fallbacks", [])]:
                error = self.policy.check(name, provider)
                if error:
                    warnings.append(f"Rule {index + 1} conflicts with fleet policy. {error}")
                    break
            if rule.get("semantic_cache") and not self.gateway.allow_cache:
                warnings.append(f"Rule {index + 1} cannot cache under the current capture settings.")
        if body["version"] != self.version:
            raise HTTPException(409, _STALE)
        return pools, warnings

    def install(self, app, require_fleet, audit):
        @app.get("/api/gateway/history")
        async def history(request: Request):
            await require_fleet(request, ROLE_ADMIN)
            rows = await self.store._dataset_read(
                """SELECT version,created,actor,restored_from,rule_count FROM gateway_revisions
                   ORDER BY version DESC LIMIT 50""", [])
            return JSONResponse(rows, headers=_HEADERS)

        @app.post("/api/gateway/preview")
        async def preview(request: Request):
            await require_fleet(request, ROLE_ADMIN)
            pools, warnings = await self._prepare(await _read(request))
            return JSONResponse({"routes": [p.rule for p in pools], "warnings": warnings}, headers=_HEADERS)

        async def commit(request, actor, body):
            async with self.lock:
                pools, warnings = await self._prepare(body)
                if warnings and "restore" not in body:
                    raise HTTPException(400, warnings[0])
                version = self.version + 1
                routes = json.dumps([p.rule for p in pools], separators=(",", ":"))
                source = body.get("restore")
                args = (version, time.time(), actor.name or actor.token_id or actor.source or "local",
                        routes, source, len(pools), body["version"])
                # The version check, immutable snapshot and audit chain share one DB transaction.
                details = {"rules": len(pools), "restored_from": source,
                           "sha256": hashlib.sha256(routes.encode()).hexdigest()}
                await audit(actor, request, "gateway_publish", str(version), json.dumps(details), change=(_INSERT, args))
                self.gateway.activate(pools)
                self.version = version
                self.startup_active = source == 0
                return JSONResponse({"version": version}, headers=_HEADERS)

        @app.post("/api/gateway/publish")
        async def publish(request: Request):
            actor = await require_fleet(request, ROLE_ADMIN)
            body = await _read(request)
            # Finish activation even if the admin closes their browser during the write.
            task = asyncio.create_task(commit(request, actor, body))
            self.pending.add(task)
            task.add_done_callback(self.pending.discard)
            return await asyncio.shield(task)
