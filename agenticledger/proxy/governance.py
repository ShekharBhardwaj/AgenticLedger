"""Opt-in proxy policy decisions, shared admission and fleet reporting."""
import asyncio
import fnmatch
import hashlib
import json
import logging
import math
import time
import uuid
from contextlib import suppress

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .auth import ROLE_ADMIN
from .governance_store import LEASE, daily_snapshot
from .normalize import normalize_request
from .reservations import estimate_call_cost

logger = logging.getLogger(__name__)
HEADER = "x-agenticledger-approval-id"
_FIELDS = {"team", "agent_name", "app_id", "user_id", "environment", "model", "provider"}
_CREATE = """INSERT INTO governance_approvals(id,fingerprint,summary,created,expires,status)
             VALUES (?,?,?,?,?,'pending')"""
_CONSUME = """UPDATE governance_approvals SET status='used'
              WHERE id=? AND fingerprint=? AND status='approved'"""
_DECIDE = """UPDATE governance_approvals SET status=?,reviewer=?,reason=?
             WHERE id=? AND status='pending'"""


def _validate(rule):
    if (not isinstance(rule, dict) or rule.keys() - _FIELDS - {"name", "effect", "tools", "min_estimate_usd"}
            or rule.get("effect") not in ("deny", "approve") or "name" not in rule):
        raise ValueError("Each governance rule needs a name, known fields and effect deny or approve.")
    for key in rule.keys() & (_FIELDS | {"name"}):
        value = rule[key]
        if not isinstance(value, str) or not value.strip() or len(value) > 128 or not value.isprintable():
            raise ValueError("Governance names and patterns must contain 1–128 printable characters.")
    if "tools" in rule and type(rule["tools"]) is not bool:
        raise ValueError("Governance tools must be a boolean.")
    amount = rule.get("min_estimate_usd", 0)
    if type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0:
        raise ValueError("Invalid governance cost threshold.")


def _matches(rule, facts, models, estimate):
    for key in rule.keys() & _FIELDS:
        values = models if key == "model" else [facts.get(key) or ""]
        if not any(fnmatch.fnmatchcase(str(v).casefold(), rule[key].casefold()) for v in values):
            return False
    if "tools" in rule and rule["tools"] != facts["tools"]:
        return False
    # A missing price cannot bypass a cost condition.
    return estimate is None or estimate >= rule.get("min_estimate_usd", 0)


async def _maintain(store, action, done):
    interval = LEASE / 3
    while True:
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(done.wait(), interval)
        release = done.is_set()
        try:
            await store.update_hold(action, release)
            interval = LEASE / 3
        except Exception:
            # Retry transient renewal failures before the lease expires.
            logger.warning("Shared budget lease maintenance failed", exc_info=True)
            interval = 30
        if release:
            return


class Governance:
    def __init__(self, config, audit_enabled, budget_action):
        if isinstance(config, str):
            config = json.loads(config)
        if config is None:
            config = {}
        if not isinstance(config, dict) or config.keys() - {"shared_budgets", "rules", "approval_minutes"}:
            raise ValueError("Invalid governance settings.")
        self.shared = config.get("shared_budgets", False)
        self.minutes = config.get("approval_minutes", 15)
        self.rules = config.get("rules", [])
        if type(self.shared) is not bool or type(self.minutes) is not int or not 1 <= self.minutes <= 1440:
            raise ValueError("Use a boolean shared_budgets and approval_minutes from 1 to 1440.")
        if self.shared and budget_action not in ("block", "both"):
            raise ValueError("Shared budgets require blocking enforcement.")
        if not isinstance(self.rules, list) or len(self.rules) > 128:
            raise ValueError("Configure at most 128 governance rules.")
        for rule in self.rules:
            _validate(rule)
        if len({rule["name"] for rule in self.rules}) != len(self.rules):
            raise ValueError("Governance rule names must be unique.")
        if (self.rules or self.shared) and not audit_enabled:
            raise ValueError("Governance requires audit logging.")
        self.tasks = set()

    async def close(self):
        # Let completed requests release their database leases on clean shutdown.
        if self.tasks:
            _, pending = await asyncio.wait(self.tasks.copy(), timeout=2)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def reserve(self, store, limits, action, reservation, unpriced):
        try:
            failed, held = await store.reserve_budget(limits, action, None if unpriced else reservation.amount)
        except Exception:
            logger.warning("Shared budget admission unavailable", exc_info=True)
            return "unavailable"
        if held:
            reservation.shared_done = asyncio.Event()
            task = asyncio.create_task(_maintain(store, action, reservation.shared_done))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        return failed

    def match(self, request, body, path, meta, route):
        req = normalize_request(body, path)
        targets = [req.model_id]
        pool = route.pool.rule if route else None
        if pool:
            targets = [*pool["targets"], *pool.get("fallbacks", [])]
        if any(not isinstance(m, str) or len(m) > 512 or not m.isprintable() for m in [req.model_id, *targets]):
            raise ValueError("Invalid model identifier.")
        costs = [estimate_call_cost(normalize_request(dict(body, model=m), path)) for m in targets]
        estimate = None if None in costs else max(costs)
        facts = dict(meta, provider=req.provider, tools=bool(body.get("tools") or body.get("functions") or req.tools))
        providers = (pool or {}).get("providers", {})
        matches = [r for r in self.rules if any(
            _matches(r, dict(facts, provider=providers.get(m, req.provider)), [req.model_id, m], estimate)
            for m in targets)]
        if not matches:
            return None
        summary = {"rules": [r["name"] for r in matches], "provider": req.provider,
                   "model": req.model_id, "targets": targets, "team": meta.get("team"),
                   "agent_name": meta.get("agent_name"), "environment": meta.get("environment"),
                   "tools": facts["tools"], "estimate_usd": estimate}
        # Bind the whole pool so weighted routing can rotate on an authorized retry.
        # Ignore transport noise, but bind credentials, request options and attribution.
        headers = [(k.hex(), v.hex()) for k, v in request.headers.raw if k.lower() not in
                   (HEADER.encode(), b"content-length", b"connection", b"user-agent", b"accept-encoding")]
        signature = [path, str(request.url.query), sorted(headers), body, meta, matches, pool, summary]
        digest = hashlib.sha256(json.dumps(signature, sort_keys=True, allow_nan=False).encode()).hexdigest()
        return any(r["effect"] == "deny" for r in matches), summary, digest

    async def gate(self, request, body, path, meta, route, audit, refuse):
        supplied = request.headers.get(HEADER)
        try:
            match = self.match(request, body, path, meta, route)
        except (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError, RecursionError):
            return await refuse("policy_denied", "Unable to evaluate governance policy.", status=400)
        if match is None:
            if supplied is not None:
                return await refuse("policy_denied", "Approval does not apply to this request.", status=403)
            return None
        denied, summary, fingerprint = match
        if denied:
            await audit(None, request, "policy_denied", details=json.dumps(summary["rules"]), actor_source="ingest")
            return await refuse("policy_denied", "A governance rule denies this request.", status=403)
        if supplied is None:
            if self.redactor:
                for field in ("model", "team", "agent_name", "environment"):
                    if summary[field]:
                        summary[field] = self.redactor.redact_text(summary[field])
                summary["targets"] = [self.redactor.redact_text(m) for m in summary["targets"]]
            ref = str(uuid.uuid4())
            now = time.time()
            values = [ref, fingerprint, json.dumps(summary), now, now + self.minutes * 60]
            await audit(None, request, "approval_requested", ref, json.dumps(summary["rules"]),
                        actor_source="ingest", change=(_CREATE, values))
            return await refuse("approval_required", "An administrator must approve this request before retrying.",
                                status=403, headers={HEADER: ref})
        try:
            ref = str(uuid.UUID(supplied))
            await audit(None, request, "approval_used", ref, actor_source="ingest",
                        change=(_CONSUME, [ref, fingerprint]))
        except (ValueError, HTTPException) as exc:
            if isinstance(exc, HTTPException) and exc.status_code != 409:
                raise
            return await refuse("approval_invalid", "Approval is pending, expired, rejected, used or mismatched.",
                                status=403)
        return None

    def install(self, app, require, audit, redactor, daily_limit):
        self.redactor = redactor

        async def admin(request):
            actor = await require(request, ROLE_ADMIN)
            if actor.projects is not None:
                raise HTTPException(403, "Governance requires fleet access.")
            return actor

        @app.get("/api/governance")
        async def governance_overview(request: Request):
            await admin(request)
            store = request.app.state.store
            now = time.time()
            rows = await store.governance_queue(now)
            daily = await daily_snapshot(store, daily_limit, now) if self.shared and daily_limit is not None else None
            for row in rows:
                row["summary"] = json.loads(row["summary"])
            return JSONResponse(dict(rules=self.rules, shared_budgets=self.shared, daily=daily, approvals=rows),
                                headers={"Cache-Control": "no-store"})

        @app.post("/api/governance/approvals/{ref}")
        async def decide(request: Request, ref: str):
            actor = await admin(request)
            try:
                ref = str(uuid.UUID(ref))
                data = await request.json()
            except (ValueError, RecursionError):
                raise HTTPException(400, "Supply an approval ID and a decision.") from None
            if (not isinstance(data, dict) or set(data) != {"decision", "reason"}
                    or data["decision"] not in ("approved", "rejected")
                    or not isinstance(data["reason"], str) or not data["reason"].strip()
                    or len(data["reason"]) > 300 or not data["reason"].isprintable()):
                raise HTTPException(400, "Approve or reject with a short reason.")
            reason = data["reason"].strip()
            if redactor:
                reason = redactor.redact_text(reason)
            reviewer = actor.name or actor.token_id or actor.person_id or actor.source
            status = data["decision"]
            await audit(actor, request, "approval_" + status, ref, reason,
                        change=(_DECIDE, [status, reviewer, reason, ref]))
            return {"status": status}

        @app.get("/api/governance/report")
        async def report(request: Request, days: int = 7):
            actor = await admin(request)
            if not 1 <= days <= 90:
                raise HTTPException(400, "Select 1–90 days.")
            until = time.time()
            since = until - days * 86400
            rows = await request.app.state.store.audit_summary(since, until)
            await audit(actor, request, "governance_report", details=f"days={days}")
            return JSONResponse(dict(since=since, until=until, total=sum(r["events"] for r in rows), rows=rows),
                                headers={"Cache-Control": "no-store"})
