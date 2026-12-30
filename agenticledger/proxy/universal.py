"""Managed chat data plane and fleet-only control plane."""
import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager, suppress

import httpx2 as httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError

from .agents import _body
from .auth import ROLE_ADMIN
from .gateway import Plan, Pool
from .guardrails import Chat, Guard, Name, Rules, Strict
from .model_routing import Decisions, Route
from .model_transport import Model, Transport

logger = logging.getLogger(__name__)


class Config(Strict):
    models: dict[Name, Model] = Field(default_factory=dict, max_length=128)
    routes: dict[Name, Route] = Field(default_factory=dict, max_length=128)
    guardrails: Rules = Field(default_factory=Rules)
    active_active: bool = False
    probe_seconds: int = Field(default=300, ge=30, le=86400)


def events(value, usage):
    """A finished, checked answer as the stream a client asked for. Nothing leaves before the whole answer
    has passed the output rules, so the first words arrive when the last ones are known."""
    choice, = value["choices"]
    message = choice["message"]
    head = {k: value[k] for k in ("id", "created", "model")} | {"object": "chat.completion.chunk"}

    def chunk(delta, finish=None):
        return head | {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    parts = [chunk({"role": "assistant", "content": message["content"] or ""})]
    if message.get("tool_calls"):
        parts.append(chunk({"tool_calls": [{"index": i, **call} for i, call in enumerate(message["tool_calls"])]}))
    parts.append(chunk({}, choice["finish_reason"]))
    if usage:
        parts.append(head | {"choices": [], "usage": value["usage"]})
    return "".join(f"data: {json.dumps(p)}\n\n" for p in parts) + "data: [DONE]\n\n"


class Universal:
    def __init__(self, raw, transport, authenticated, audit_enabled):
        try:
            self.config = Config.model_validate(json.loads(raw) if isinstance(raw, str) else
                                                {} if raw is None else raw)
        except ValueError:
            raise ValueError("Invalid managed_gateway configuration. Check model, route and policy fields.") from None
        cfg = self.config
        if cfg.routes and (not audit_enabled or not (authenticated or isinstance(transport, httpx.MockTransport))):
            raise ValueError("Managed routes require dashboard authentication and auditing.")
        if bool(cfg.models) != bool(cfg.routes):
            raise ValueError("Configure managed models and routes together.")
        self.guard = Guard(cfg.guardrails)
        self.routes = {}
        self.transport = Transport(cfg.models, transport)
        self.pools = {}
        for name, rule in cfg.routes.items():
            models = rule.targets + ([rule.candidate] if rule.candidate else [])
            if len(set(models)) != len(models) or not set(models) <= cfg.models.keys():
                raise ValueError("Each route needs distinct, registered models.")
            if rule.candidate and (not rule.required_text or not rule.required_text.strip()):
                raise ValueError("Set a required answer phrase before offering a trial.")
            if rule.tools and rule.candidate:
                raise ValueError("A trial checks a phrase in the answer, so its route cannot offer tools.")
            self.routes[name] = Decisions(name, rule, hashlib.sha256(cfg.model_dump_json().encode()).hexdigest())
            pool = Pool(dict(provider="openai", model=name, targets=dict.fromkeys(models, 1)))
            pool.rule["providers"] = {m: cfg.models[m].provider for m in models}
            self.pools[name] = pool

    @asynccontextmanager
    async def running(self, store, leader):
        if not self.routes:
            yield
            return
        self.store = store
        hooks = {"request": [leader.before_dispatch]} if leader else {}
        async with httpx.AsyncClient(transport=self.transport.mock, trust_env=False, follow_redirects=False,
                                     timeout=55, event_hooks=hooks) as client:
            self.transport.client = client

            async def monitor():
                while True:
                    for model in self.config.models:
                        await self.transport.attempt(model)
                    await asyncio.sleep(self.config.probe_seconds)

            task = asyncio.create_task(monitor())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def prepare(self, body, team, incident):
        if not body or not isinstance(body.get("model"), str):
            raise HTTPException(400, "Choose a chat route.")
        alias = body["model"]
        if alias not in self.routes or team not in self.config.routes[alias].teams:
            await incident("input", "route denied")
            raise HTTPException(403, "Route unavailable for this team.")
        rule = self.config.routes[alias]
        if body.keys() & {"functions", "function_call"} or (not rule.tools and body.keys() & {"tools", "tool_choice"}):
            await incident("input", "tool request denied")
            raise HTTPException(403, "This route is for text. Set tools = true on it to let models ask for tools.")
        try:
            if "max_completion_tokens" in body:
                if "max_tokens" in body:
                    raise ValueError()
                body = {("max_tokens" if k == "max_completion_tokens" else k): v for k, v in body.items()}
            chat = Chat.model_validate(body)
            messages = chat.messages
            if not rule.tools and (len(messages) > 100 or any(m.role == "tool" or m.tool_calls for m in messages)):
                raise ValueError()
        except (ValidationError, ValueError):
            raise HTTPException(400, "Use alternating text messages ending in a user turn or a tool result, and only "
                                     "the documented options.") from None
        masked = False

        async def checked(inspect, text):
            nonlocal masked
            if not text:
                return text
            reason, text = inspect(text, "input")
            if not text:
                await incident("input", reason)
                raise HTTPException(403, "Input blocked by gateway policy.")
            masked |= reason == "masked"
            return text

        for m in messages:
            m.content = await checked(self.guard.inspect, m.content)
            for call in m.tool_calls or []:
                call.function.arguments = await checked(self.guard.inspect_json, call.function.arguments)
        clean = chat.model_dump(exclude_none=True, exclude={"stream", "stream_options"})
        if chat.tools:
            clean["tools"] = json.loads(await checked(self.guard.inspect_json, json.dumps(clean["tools"])))
        if masked:
            await incident("input", "masked")
        return clean, self.pools[alias]

    def screen(self, message):
        """Apply the output rules to an answer in place: its text, and what it asks tools to do."""
        found = "allowed"
        if message["content"]:
            found, message["content"] = self.guard.inspect(message["content"], "output")
        for call in message.get("tool_calls") or []:
            if found not in ("allowed", "masked"):
                break
            reason, arguments = self.guard.inspect_json(call["function"]["arguments"], "output")
            call["function"]["arguments"] = arguments
            found = reason if reason != "allowed" else found
        return found

    async def send(self, plan, body, ref, allowed, incident):
        route = self.routes[body["model"]]
        await allowed()
        plan.models = await self.store.update_route(route.name, route.reserve(ref, body))
        for model in plan.models:
            await allowed()
            plan.attempts += 1
            body["model"] = model
            status, value, retry, elapsed = await self.transport.attempt(model, body)
            reason = "allowed"
            unusable = value.pop("unusable", False) if value else False
            if value and not unusable:
                message = value["choices"][0]["message"]
                reason = self.screen(message)
            withheld = 502 if unusable else 403 if reason not in ("allowed", "masked") else None
            # A successful provider response has billable usage even if the audit
            # sink or trial store fails. Preserve usage for capture and fail closed.
            if reason != "allowed":
                try:
                    await incident("output", reason)
                except HTTPException:
                    withheld = 503
            try:
                passed = await self.store.update_route(
                    route.name, route.observe(ref, model, value, elapsed, retry, bool(withheld)))
            except Exception:
                logger.exception("Could not record managed route outcome for %s", route.name)
                if not value:
                    raise HTTPException(503, "Gateway outcome storage unavailable.") from None
                withheld, passed = 503, False
            if model == route.candidate and not passed:
                try:
                    await incident("trial", "candidate failed checks")
                except HTTPException:
                    withheld = 503
                withheld = withheld or 403
            if value:
                if withheld and not unusable:
                    message["content"] = "[blocked]"
                    message.pop("tool_calls", None)
                return httpx.Response(200, json=value), withheld
            if withheld == 503:
                raise HTTPException(503, "Gateway audit unavailable.")
            if not retry:
                break
        return httpx.Response(429 if status == 429 else 502, json={"error": {
            "type": "upstream_error", "message": "No confirmed provider response."}}), None

    def plan(self, pool):
        return Plan(pool, list(pool.rule["targets"]))

    def install(self, app, require, audit):
        @app.get("/api/managed")
        async def overview(request: Request):
            await require(request, ROLE_ADMIN)
            store = app.state.store
            rows = await store._dataset_read("SELECT name,snapshot FROM managed_routes", [])
            raw = {row["name"]: row["snapshot"] for row in rows}
            routes = []
            for name, route in self.routes.items():
                state = route.read(raw.get(name))
                routes.append(dict(name=name, **route.rule.model_dump(), metrics=state["metrics"],
                                   trial=state["trial"], projected=route.recommendation(state)))
            return JSONResponse(dict(routes=routes, active_active=self.config.active_active,
                demo=isinstance(self.transport.mock, httpx.MockTransport) and hasattr(app.state, "scenarios"),
                providers=[dict(model=m, provider=s.provider, health=self.transport.health.get(m))
                           for m, s in self.config.models.items()],
                guardrails=self.config.guardrails.model_dump(),
                incidents=await store.list_audit(limit=25, action="guardrail")),
                headers={"Cache-Control": "no-store"})

        if isinstance(self.transport.mock, httpx.MockTransport):
            @app.post("/api/managed/demo/{scenario}")
            async def demonstrate(request: Request, scenario: str):
                await require(request, ROLE_ADMIN)
                if not hasattr(app.state, "scenarios") or scenario not in ("failure", "blocked", "baseline", "regression"):
                    raise HTTPException(404, "Unknown demo step.")
                token, alias, agent, question = app.state.scenarios[scenario]
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url="http://127.0.0.1") as client:
                    response = await client.post("/ai/v1/chat/completions", headers={
                        "authorization": "Bearer " + token, "x-agenticledger-agent-name": agent,
                        "x-agenticledger-session-id": "demo-" + scenario,
                    }, json=dict(model=alias, messages=[dict(role="user", content=question)]))
                value = response.json()
                return dict(status=response.status_code, model=response.headers.get("x-agenticledger-model"),
                            action_id=response.headers.get("x-agenticledger-action-id"),
                            attempts=response.headers.get("x-agenticledger-attempts"),
                            answer=value["choices"][0]["message"]["content"] if response.is_success else
                            value.get("detail") or value.get("error", {}).get("message"))

        @app.post("/api/managed/simulate")
        async def simulate(request: Request):
            await require(request, ROLE_ADMIN)
            body = await _body(request)
            text, direction = body.get("text"), body.get("direction")
            if not isinstance(text, str) or not 1 <= len(text) <= 32768 or direction not in ("input", "output"):
                raise HTTPException(400, "Supply text and direction.")
            reason, result = self.guard.inspect(text, direction)
            return JSONResponse(dict(reason=reason, result=result), headers={"Cache-Control": "no-store"})

        @app.post("/api/managed/probe/{model}")
        async def probe(request: Request, model: str):
            actor = await require(request, ROLE_ADMIN)
            if model not in self.config.models:
                raise HTTPException(404, "Unknown model.")
            await audit(actor, request, "connection_test", model, required=True)
            await self.transport.attempt(model)
            return self.transport.health[model]

        @app.post("/api/managed/trial/{name}/{action}")
        async def trial(request: Request, name: str, action: str):
            actor = await require(request, ROLE_ADMIN)
            if name not in self.routes or action not in ("start", "stop"):
                raise HTTPException(404, "Unknown trial.")
            await audit(actor, request, "trial_" + action + "_requested", name, required=True)
            return await app.state.store.update_route(name, self.routes[name].change(action))
