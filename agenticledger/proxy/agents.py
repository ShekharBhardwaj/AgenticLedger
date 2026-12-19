"""Agent identities, exact MCP grants and directed agent-to-agent handoffs."""
import asyncio
import json
import re
import secrets
import time
import uuid

import httpx2 as httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .agent_transport import VERSION, Delivery, DeliveryError, Destination
from .auth import ROLE_ADMIN, Principal, hash_token
from .inbox import Inbox
from .mcp import _err, _ok

_ID = re.compile(r"[a-z][a-z0-9_-]{0,62}")
_TOOL = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
PREFIX = "agla_"
_PRIVATE = {"Cache-Control": "no-store"}


def _table(raw):
    if not isinstance(raw, dict) or len(raw) > 128 or not all(_ID.fullmatch(k) for k in raw):
        raise ValueError("Use up to 128 named agents or servers with lowercase identifiers.")
    return raw


def _names(raw):
    if (not isinstance(raw, list) or len(raw) > 256 or not all(isinstance(v, str) for v in raw)
            or len(set(raw)) != len(raw)):
        raise ValueError("Expected a list of unique MCP grants or recipients.")
    return set(raw)


async def _body(request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 256 * 1024:
            raise HTTPException(413, "Request too large.")
        data.extend(chunk)
    try:
        value = json.loads(data.decode("utf-8"))
        # Reject nonfinite numbers and lone surrogates before any network request.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise HTTPException(400, "Expected a single JSON object.")


class AgentGateway:
    def __init__(self, config, authenticated, audit_enabled):
        if isinstance(config, str):
            config = json.loads(config)
        if config is None:
            config = {}
        if not isinstance(config, dict) or config.keys() - {"servers", "identities", "preview_only", "a2a_url"}:
            raise ValueError("Invalid agents configuration.")
        self.preview = config.get("preview_only", False)
        if type(self.preview) is not bool:
            raise ValueError("preview_only must be a boolean.")
        self.servers = {k: Destination.parse(v) for k, v in _table(config.get("servers", {})).items()}
        identities = _table(config.get("identities", {}))
        self.a2a_url = Destination.parse({"url": config["a2a_url"]}).url.rstrip("/") if "a2a_url" in config else None
        self.a2a_peers = set()
        self.inboxes = {}
        self.queued = set()
        self.tools = {}
        self.handoffs = {}
        self.templates = {}
        self.grants = {"tools": self.tools, "resources": {}, "prompts": {}}
        for name, policy in identities.items():
            if not isinstance(policy, dict) or policy.keys() - {"tools", "resources", "prompts", "handoffs", "inbox", "templates"}:
                raise ValueError("Unknown agent permission.")
            if policy.get("inbox") == {"mode": "queue"}:
                self.queued.add(name)
                self.inboxes[name] = None
            elif "inbox" in policy:
                inbox = policy["inbox"]
                if isinstance(inbox, dict) and inbox.get("mode") == "a2a":
                    self.a2a_peers.add(name)
                    inbox = {k: v for k, v in inbox.items() if k != "mode"}
                self.inboxes[name] = Destination.parse(inbox, inbox=not self.preview)
            for family, grants in self.grants.items():
                grants[name] = _names(policy.get(family, []))
                for grant in grants[name]:
                    server, _, item = grant.partition("/")
                    valid = (re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[!-~]{1,1024}", item)
                             if family == "resources" else _TOOL.fullmatch(item))
                    if server not in self.servers or not valid:
                        raise ValueError("Specify a configured server and exact MCP name or resource URI.")
            # Each advertised expansion must already be an exact resource grant.
            self.templates[name] = {}
            for template in _names(policy.get("templates", [])):
                server, _, uri = template.partition("/")
                prefix, marker, suffix = uri.partition("{id}")
                if (not marker or "{" in prefix + suffix or "}" in prefix + suffix or server not in self.servers
                        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[!-~]{1,1024}", uri)):
                    raise ValueError("Use an MCP template with a single {id} field.")
                pattern = re.compile(re.escape(server + "/" + prefix) + r"([a-zA-Z0-9_-]+)" + re.escape(suffix))
                values = sorted(m[1] for grant in self.grants["resources"][name] if (m := pattern.fullmatch(grant)))
                if not values:
                    raise ValueError("Each template needs a matching resource grant.")
                self.templates[name].setdefault(server, {})[uri] = values
            self.handoffs[name] = _names(policy.get("handoffs", []))
        for name, peers in self.handoffs.items():
            if name in peers or peers - self.inboxes.keys():
                raise ValueError("Every handoff needs a different registered recipient with an inbox.")
        if (self.servers or identities) and not self.preview and not (authenticated and audit_enabled):
            raise ValueError("Agent execution requires dashboard authentication and auditing.")
        self.enabled = bool(identities) and not self.preview
        self.inbox = Inbox() if self.enabled and self.queued else None
        self.transport = None

    def policy(self, name):
        return dict(id=name, handoffs=sorted(self.handoffs[name]), receives=name in self.inboxes,
                    **{k: sorted(grants[name]) for k, grants in self.grants.items()})

    def permits(self, name, kind, target):
        return target in (self.handoffs if kind == "handoff" else self.grants[kind + "s"])[name]

    def install(self, app, require, audit, leader):
        async def admin(request):
            actor = await require(request, ROLE_ADMIN)
            if actor.projects is not None:
                raise HTTPException(403, "Agent management requires fleet access.")
            return actor

        async def identify(request):
            if not self.enabled:
                raise HTTPException(404, "Agent execution is disabled.")
            if "origin" in request.headers or request.url.query:
                raise HTTPException(403, "Use a server client without an Origin or query string.")
            headers = request.headers.getlist("authorization")
            raw = headers[0].split() if len(headers) == 1 else []
            if len(raw) != 2 or raw[0].lower() != "bearer" or not raw[1].startswith(PREFIX):
                raise HTTPException(401, "An agent bearer credential is required.")
            card = await app.state.store.get_token_by_hash(hash_token(raw[1]))
            if (not card or card["role"] != "agent" or card.get("revoked_at") is not None
                    or (card.get("expires_at") or 0) <= time.time() or card["name"] not in self.tools):
                await audit(None, request, "agent_rejected", actor_source="rejected")
                raise HTTPException(403, "Invalid, disabled or expired agent.")
            return Principal("agent", "agent", card["token_id"], card["name"])

        @app.get("/api/agents")
        async def registry(request: Request):
            await admin(request)
            credentials = []
            if self.enabled:
                now = time.time()
                credentials = [{"agent": row["name"], "token_id": row["token_id"], "expires_at": row["expires_at"]}
                               for row in await app.state.store.list_tokens() if row["role"] == "agent"
                               and row["revoked_at"] is None and (row["expires_at"] or 0) > now]
            return JSONResponse({"agents": [self.policy(name) for name in sorted(self.tools)],
                                 "credentials": credentials, "enabled": self.enabled,
                                 "preview_only": self.preview}, headers=_PRIVATE)

        @app.post("/api/agents/{name}/preview")
        async def preview(request: Request, name: str):
            await admin(request)
            data = await _body(request)
            kind, target = data.get("kind"), data.get("target")
            if (name not in self.tools or kind not in ("tool", "resource", "prompt", "handoff") or not isinstance(target, str)
                    or not target or len(target) > 1200):
                raise HTTPException(400, "Choose a registered agent, action and target.")
            return JSONResponse({"allowed": self.permits(name, kind, target),
                                 "stopped": bool(app.state.calls_stopped)}, headers=_PRIVATE)

        @app.post("/api/agents/{name}/credentials")
        async def issue(request: Request, name: str):
            actor = await admin(request)
            if not self.enabled or name not in self.tools:
                raise HTTPException(404, "No executable agent with that ID.")
            data = await _body(request)
            hours = data.get("hours", 24)
            if data.keys() - {"hours"} or type(hours) is not int or not 1 <= hours <= 720:
                raise HTTPException(400, "Choose an expiry from 1 to 720 hours.")
            now = time.time()
            token_id, raw = str(uuid.uuid4()), PREFIX + secrets.token_urlsafe(32)
            expires = now + hours * 3600
            await audit(actor, request, "agent_credential_issue", name, token_id, required=True)
            await app.state.store.create_token(token_id, name, hash_token(raw), "agent", now, expires)
            return JSONResponse(dict(token=raw, token_id=token_id, agent=name, expires_at=expires),
                                status_code=201, headers=_PRIVATE)

        @app.get("/agents/me")
        async def me(request: Request):
            return JSONResponse(self.policy((await identify(request)).name), headers=_PRIVATE)

        async def check_dispatch(request, actor, generation):
            current = await identify(request)
            if current != actor or app.state.calls_stopped or generation != app.state.stop_generation:
                raise HTTPException(403, "Agent dispatch stopped.")

        async def dispatch(request, actor, kind, target, destination, operation):
            generation = app.state.stop_generation
            if app.state.calls_stopped:
                await audit(actor, request, "agent_stopped", target, actor.token_id)
                raise HTTPException(403, "Operator stop is active.")
            await audit(actor, request, "agent_" + kind, target, actor.token_id, required=True)

            async def guard(outbound):
                if leader:
                    await leader.before_dispatch(outbound)
                await check_dispatch(request, actor, generation)

            delivery = Delivery(destination, guard, self.transport)

            async def send():
                async with delivery.client:
                    value = await operation(delivery)
                    json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
                    return value

            try:
                result = await asyncio.wait_for(send(), timeout=30)
            except HTTPException:
                await audit(actor, request, "agent_interrupted", target, actor.token_id)
                raise
            except (DeliveryError, httpx.HTTPError, asyncio.TimeoutError, ValueError, RecursionError):
                await audit(actor, request, "agent_delivery_failed", target, actor.token_id)
                raise HTTPException(502, "No confirmed result. Check delivery before retrying.") from None
            outcome = "agent_tool_error" if result and result.get("isError") else "agent_delivered"
            await audit(actor, request, outcome, target, actor.token_id)
            return result

        @app.post("/agents/handoff/{recipient}")
        async def handoff(request: Request, recipient: str):
            actor = await identify(request)
            receipt = await deliver(request, recipient, actor, await _body(request),
                                    request.headers.get("idempotency-key"))
            return JSONResponse(receipt, status_code=202, headers=_PRIVATE)

        async def deliver(request, recipient, actor, data, key):
            generation = app.state.stop_generation
            if not self.permits(actor.name, "handoff", recipient):
                await audit(actor, request, "agent_handoff_denied", recipient if _ID.fullmatch(recipient) else None,
                            actor.token_id)
                raise HTTPException(403, "This handoff is not permitted.")
            if (set(data) != {"message"} or not isinstance(data["message"], str)
                    or not data["message"].strip() or len(data["message"]) > 16000):
                raise HTTPException(400, "Send one message with at most 16,000 characters.")
            envelope = {"id": str(uuid.uuid4()), "from": actor.name, "to": recipient, "message": data["message"]}
            if recipient in self.queued:
                if app.state.calls_stopped:
                    raise HTTPException(403, "Operator stop is active.")
                await audit(actor, request, "agent_enqueue", recipient, actor.token_id, required=True)
                await check_dispatch(request, actor, generation)
                return await self.inbox.enqueue(app.state.store, envelope, key)

            async def transfer(delivery):
                if recipient in self.a2a_peers:
                    from .a2a import message
                    result = await delivery.rpc("message/send", {
                        "message": message(data["message"], envelope["id"], "user")})
                    if result.get("kind") not in ("message", "task"):
                        raise DeliveryError
                    if result.get("kind") == "task":
                        status = result.get("status")
                        if not isinstance(status, dict) or status.get("state") not in ("submitted", "working", "completed"):
                            raise DeliveryError
                    return None
                return await delivery.post(envelope, reply=False)

            await dispatch(request, actor, "handoff", recipient, self.inboxes[recipient], transfer)
            return {"id": envelope["id"], "recipient": recipient}

        if self.a2a_url:
            from . import a2a
            a2a.install(app, self, identify, audit, deliver)

        @app.post("/agents/inbox/claim")
        async def claim(request: Request):
            generation = app.state.stop_generation
            actor = await identify(request)
            if actor.name not in self.queued or app.state.calls_stopped:
                raise HTTPException(403, "Inbox unavailable.")
            senders = sorted(name for name, peers in self.handoffs.items() if actor.name in peers)
            await audit(actor, request, "agent_claim", actor.name, actor.token_id, required=True)
            await check_dispatch(request, actor, generation)
            delivery = await self.inbox.claim(app.state.store, actor.name, senders)
            return JSONResponse({"delivery": delivery}, headers=_PRIVATE)

        @app.post("/agents/inbox/{ref}/ack")
        async def acknowledge(request: Request, ref: str):
            actor = await identify(request)
            if actor.name not in self.queued or not re.fullmatch("[0-9a-f]{64}", ref):
                raise HTTPException(403, "Inbox unavailable.")
            lease = (await _body(request)).get("lease")
            await audit(actor, request, "agent_ack", ref, actor.token_id, required=True)
            await identify(request)
            await self.inbox.ack(app.state.store, actor.name, ref, lease)
            return {"acknowledged": True}

        @app.get("/agents/mcp/{server}")
        async def no_stream(server: str):
            return Response(status_code=405, headers={"Allow": "POST"})

        @app.post("/agents/mcp/{server}")
        async def mcp(request: Request, server: str):
            actor = await identify(request)
            grants = {family: {g.split("/", 1)[1] for g in policies[actor.name] if g.startswith(server + "/")}
                      for family, policies in self.grants.items()}
            if not any(grants.values()):
                await audit(actor, request, "agent_server_denied", server if _ID.fullmatch(server) else None,
                            actor.token_id)
                raise HTTPException(403, "No access to that MCP server.")
            if request.headers.get("mcp-protocol-version", VERSION) != VERSION:
                raise HTTPException(400, "Unsupported protocol version.")
            body = await _body(request)
            ref, method, params = body.get("id"), body.get("method"), body.get("params", {})
            if body.get("jsonrpc") != "2.0" or not isinstance(params, dict) or not isinstance(method, str):
                return JSONResponse(_err(None, -32600, "Invalid request"), status_code=400)
            if method.startswith("notifications/") and "id" not in body:
                return Response(status_code=202)
            if type(ref) not in (str, int):
                return JSONResponse(_err(None, -32600, "A request ID is required"), status_code=400)
            capabilities = {k: {} for k, values in grants.items() if values}
            templates = self.templates[actor.name].get(server, {})
            if templates:
                capabilities["completions"] = {}
            if method == "initialize":
                return JSONResponse(_ok(ref, {"protocolVersion": VERSION, "capabilities": capabilities,
                                              "serverInfo": {"name": "agenticledger", "version": "1"}}))
            if method == "ping":
                return JSONResponse(_ok(ref, {}))
            if method == "resources/templates/list" and "resources" in capabilities:
                entries = [{"name": key, "uriTemplate": key} for key in sorted(templates)]
                return JSONResponse(_ok(ref, {"resourceTemplates": entries}), headers=_PRIVATE)
            if method == "completion/complete" and templates:
                resource, arg = params.get("ref"), params.get("argument")
                if (not isinstance(resource, dict) or resource.get("type") != "ref/resource"
                        or not isinstance(resource.get("uri"), str) or not isinstance(arg, dict)
                        or arg.get("name") != "id" or not isinstance(arg.get("value"), str)):
                    return JSONResponse(_err(ref, -32602, "Expected a resource template and id prefix."))
                allowed = templates.get(resource["uri"])
                if allowed is None:
                    return JSONResponse(_err(ref, -32003, "Access denied."), headers=_PRIVATE)
                matches = [v for v in allowed if v.startswith(arg["value"])]
                return JSONResponse(_ok(ref, {"completion": {"values": matches[:100], "total": len(matches),
                                                          "hasMore": len(matches) > 100}}), headers=_PRIVATE)
            family = method.partition("/")[0]
            verbs = {"tools": "call", "resources": "read", "prompts": "get"}
            if family not in capabilities or method not in (family + "/list", family + "/" + verbs[family]):
                return JSONResponse(_err(ref, -32601, "Unsupported method"))
            item, target, kind = None, server, "discover"
            arguments = params.get("arguments", {})
            if method != family + "/list":
                item = params.get("uri" if family == "resources" else "name")
                if (not isinstance(item, str) or not item or not isinstance(arguments, dict)
                        or (family == "prompts" and not all(isinstance(v, str) for v in arguments.values()))):
                    return JSONResponse(_err(ref, -32602, "Invalid MCP parameters."))
                kind = family[:-1]
                # Resource URIs may contain sensitive path segments. Keep them out of the audit trail.
                target = server + "/" + item if family != "resources" and _TOOL.fullmatch(item) else server
                if not self.permits(actor.name, kind, server + "/" + item):
                    await audit(actor, request, "agent_" + kind + "_denied", target, actor.token_id)
                    return JSONResponse(_err(ref, -32003, "Access denied."), headers=_PRIVATE)
            result = await dispatch(request, actor, kind, target, self.servers[server],
                                    lambda delivery: delivery.mcp(grants[family], item, arguments, family))
            return JSONResponse(_ok(ref, result), headers=_PRIVATE)

        # Keep misspelled paths and unsupported methods out of the transparent LLM relay.
        @app.api_route("/agents/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
        async def unknown_agent_route(rest: str):
            raise HTTPException(404, "Unknown agent endpoint.")
