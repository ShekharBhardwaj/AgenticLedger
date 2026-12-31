"""Agent identities, exact MCP grants and directed agent-to-agent handoffs."""
import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

import httpx2 as httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import Headers

from . import agent_signin
from .agent_checks import PIN_MODES, SEARCH_TOOLS, Limits, Over, Pins, best_tools
from .agent_openapi import Caller as ApiCall
from .agent_policy import ACTIONS, Decision, Policy, attribute_types, names, typed
from .agent_sessions import Full, Sessions
from .agent_signin import signed_in, still_allowed
from .agent_stdio import Pipe, Processes
from .agent_tokens import TokenError, issuers, unverified
from .agent_transport import (
    VERSION,
    Delivery,
    DeliveryError,
    Destination,
    NotLocal,
    Rejected,
    SessionLost,
    Shared,
    Withheld,
    local_networks,
    resolve,
)
from .auth import ROLE_ADMIN, Principal, hash_token
from .inbox import Inbox
from .mcp import _err, _ok
from .people import name_of, owner
from .tool_record import ISSUER, REASONS, labels, recorded

logger = logging.getLogger("agenticledger.agents")

_ID = re.compile(r"[a-z][a-z0-9_-]{0,62}")
_TOOL = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
PREFIX = "agla_"
_PRIVATE = {"Cache-Control": "no-store"}
_JTI = re.compile(r"[A-Za-z0-9._~-]{1,128}")
# Versions the gateway speaks to its own callers. Tool servers may answer with older ones too.
SERVED = (VERSION, "2025-11-25")
# Between a server's ID and a tool's name, on the address that serves every server at once.
JOIN = "__"
# A server's own failure, inside an answer from the address that serves several.
_FAILED = -32000
_VERBS = {"tools": "call", "resources": "read", "prompts": "get"}
_LISTS = ("tools", "resources", "prompts", "handoffs", "templates")
_KINDS = {"tools": "tool", "resources": "resource", "prompts": "prompt"}
_GRANTED = Decision(True, None, ("grants",))
_NOT_GRANTED = Decision(False, "not_granted", ("grants",))


@dataclass
class Caller(Principal):
    """A verified caller of the gateway: who vouched for it, and what it carries.

    Roles and attributes only ever come from a signed token or from the
    ledger's own credential store. Never from a header.
    """
    issuer: str = ISSUER
    roles: tuple = ()
    attributes: dict = field(default_factory=dict)
    entity: str = ""          # the ID the rules see: unique across issuers
    expires: float | None = None   # when a credential the ledger issued runs out
    person: str = ""          # who the credential belongs to, as records write them

    @property
    def identity(self):
        """The configured identity this caller is, or None for a caller an identity service vouched for.
        Inboxes, templates and the configuration's lists belong to configured identities only."""
        return self.name if self.issuer == ISSUER else None

    def ref(self, decision=None):
        """How the audit trail points at the credential, and at the rules that decided."""
        parts = [self.token_id] if self.issuer == ISSUER else [
            "issuer=" + self.issuer, self.token_id and "jti=" + self.token_id]
        parts.append(self.person_id and "person=" + self.person_id)
        if decision is not None and decision.rules != ("grants",):
            # A rule that could not be evaluated is marked with "!".
            rules = decision.rules + tuple("!" + name for name in decision.errors)
            parts += [decision.reason and "reason=" + decision.reason, rules and "rules=" + ",".join(rules)]
        return " ".join(part for part in parts if part) or None


class _NoRequest:
    """Stands in for a request in the audit trail when the ledger itself ends a session."""
    client, headers = None, Headers()


class _Shown:
    """The names a caller is shown in a list: everything the rules do not refuse outright."""

    def __init__(self, rules, caller, kind, server):
        self.rules, self.caller, self.kind, self.server = rules, caller, kind, server

    def __contains__(self, item):
        # A name the record cannot carry is never shown and never delivered.
        if self.kind != "resource" and not (isinstance(item, str) and _TOOL.fullmatch(item)):
            return False
        return self.rules.possible(self.caller, self.kind, self.server, item)


def _table(raw):
    if not isinstance(raw, dict) or len(raw) > 128 or not all(_ID.fullmatch(k) for k in raw):
        raise ValueError("Use up to 128 named agents or servers with lowercase identifiers.")
    return raw


def _names(raw):
    if (not isinstance(raw, list) or len(raw) > 256 or not all(isinstance(v, str) for v in raw)
            or len(set(raw)) != len(raw)):
        raise ValueError("Expected a list of unique MCP grants or recipients.")
    return set(raw)


def _shared_name(server, name):
    return server + JOIN + name


def _shared_uri(server, uri):
    # An underscore is not allowed in a URI's scheme, and strict clients would drop the whole list.
    return server.replace("_", ".") + "+" + uri


def _owner(servers, name, family):
    """Which server a name from the shared address belongs to, and what that server calls it."""
    if family == "resources":
        server, _, item = name.partition("+")
        server = server.replace(".", "_")
        return (server, item) if server in servers else (None, name)
    # The longest matching ID, so that "shop" and "shop__eu" can sit side by side.
    server = max((s for s in servers if name.startswith(s + JOIN)), key=len, default=None)
    return (server, name[len(server) + len(JOIN):]) if server else (None, name)


def _shared_links(server, content):
    """Resources a tool result points at, under the address the caller can read them from."""
    out = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "resource_link" and isinstance(part.get("uri"), str):
            part = {**part, "uri": _shared_uri(server, part["uri"])}
        elif (isinstance(part, dict) and part.get("type") == "resource" and isinstance(part.get("resource"), dict)
                and isinstance(part["resource"].get("uri"), str)):
            part = {**part, "resource": {**part["resource"], "uri": _shared_uri(server, part["resource"]["uri"])}}
        out.append(part)
    return out


def _named_call(body):
    """The tool call, resource read or prompt request a body asks for, if it is one."""
    method, params = body.get("method"), body.get("params")
    family = {"tools/call": "tools", "resources/read": "resources", "prompts/get": "prompts"}.get(
        method if isinstance(method, str) else None)
    if not family or not isinstance(params, dict):
        return None
    item, arguments = params.get("uri" if family == "resources" else "name"), params.get("arguments", {})
    if not isinstance(item, str) or not item or not isinstance(arguments, dict):
        return None
    return family[:-1], item, arguments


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


class Settings:
    """Everything the [agents] settings decide, read and checked in one go. Never changed afterwards:
    new settings are a new object, so a request that started under one never sees half of another."""

    def __init__(self, config, authenticated, audit_enabled):
        if isinstance(config, str):
            config = json.loads(config)
        if config is None:
            config = {}
        self.config, rules_text = config, ""
        if not isinstance(config, dict) or config.keys() - {
                "servers", "identities", "preview_only", "a2a_url", "local_networks",
                "roles", "attributes", "issuers", "policy_file", "policy_mode", "sessions_per_agent",
                "pin_tools", "limits"}:
            raise ValueError("Invalid agents configuration.")
        self.roles = names(config.get("roles", []), "roles")
        self.attributes = attribute_types(config.get("attributes", {}))
        self.issuers = issuers(config.get("issuers", {}))
        policy_file = config.get("policy_file")
        self.mode = "lists" if policy_file is None else config.get("policy_mode", "enforce")
        if self.mode not in ("lists", "enforce", "log_only") or ("policy_mode" in config and policy_file is None):
            raise ValueError('policy_mode is "enforce" or "log_only", and needs a policy_file.')
        if self.issuers and policy_file is None:
            raise ValueError("Callers from an identity service are decided by rules. Set policy_file.")
        self.networks = local_networks(config.get("local_networks", []))
        self.preview = config.get("preview_only", False)
        if type(self.preview) is not bool:
            raise ValueError("preview_only must be a boolean.")
        pin, pins = config.get("pin_tools", "warn"), {}
        servers = dict(_table(config.get("servers", {})))
        for name, entry in servers.items():
            if isinstance(entry, dict) and "pin_tools" in entry:
                pins[name] = entry["pin_tools"]
                servers[name] = {k: v for k, v in entry.items() if k != "pin_tools"}
        if any(mode not in PIN_MODES for mode in (pin, *pins.values())):
            raise ValueError('pin_tools is "off", "warn" or "block".')
        self.pins = Pins(pin, pins)
        self.servers = {k: Destination.parse(v, networks=self.networks, server=True) for k, v in servers.items()}
        self.limits = Limits(config.get("limits", []), self.servers, _table(config.get("identities", {})))
        per_agent = config.get("sessions_per_agent", 8)
        if type(per_agent) is not int or not 1 <= per_agent <= 64:
            raise ValueError("sessions_per_agent must be a whole number from 1 to 64.")
        self.per_agent = per_agent
        identities = _table(config.get("identities", {}))
        self.a2a_url = Destination.parse({"url": config["a2a_url"]}).url.rstrip("/") if "a2a_url" in config else None
        self.a2a_peers = set()
        self.inboxes = {}
        self.queued = set()
        self.people = {}        # who may connect as each agent by signing in
        self.tools = {}
        self.handoffs = {}
        self.templates = {}
        self.grants = {"tools": self.tools, "resources": {}, "prompts": {}}
        for name, policy in identities.items():
            if not isinstance(policy, dict) or policy.keys() - {"tools", "resources", "prompts", "handoffs", "inbox", "templates", "people"}:
                raise ValueError("Unknown agent permission.")
            if self.mode == "enforce" and policy.keys() & set(_LISTS):
                # One source of policy: lists and a policy file are never both in force.
                raise ValueError(
                    f"The policy file decides, so remove {', '.join(sorted(policy.keys() & set(_LISTS)))} from "
                    f"agent {name}. To try the rules while the lists still decide, set policy_mode = \"log_only\".")
            people = policy.get("people", [])
            if (not isinstance(people, list) or len(people) > 500
                    or not all(isinstance(p, str) and p.strip() == p and 0 < len(p) <= 200 for p in people)):
                raise ValueError(f'people of agent {name} is a list of names or email addresses, "group:NAME", or "*".')
            self.people[name] = frozenset(p.lower() for p in people)
            if policy.get("inbox") == {"mode": "queue"}:
                self.queued.add(name)
                self.inboxes[name] = None
            elif "inbox" in policy:
                inbox = policy["inbox"]
                if isinstance(inbox, dict) and inbox.get("mode") == "a2a":
                    self.a2a_peers.add(name)
                    inbox = {k: v for k, v in inbox.items() if k != "mode"}
                self.inboxes[name] = Destination.parse(inbox, inbox=not self.preview, networks=self.networks)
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
        if (self.servers or identities or self.issuers) and not self.preview and not (authenticated and audit_enabled):
            raise ValueError("Agent execution requires dashboard authentication and auditing.")
        self.enabled = bool(identities or self.issuers) and not self.preview
        self.inbox = Inbox() if self.enabled and self.queued else None
        self.rules = None
        if policy_file is not None:
            path = Path(policy_file).expanduser() if isinstance(policy_file, str) else None
            if path is None or not path.is_absolute():
                raise ValueError("policy_file must be a full path.")
            try:
                if path.stat().st_size > 1024 * 1024:
                    raise ValueError("The policy file is larger than 1 MB.")
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as error:
                raise ValueError(f"Cannot read the policy file {path}: {error}") from None
            rules_text = text
            self.rules = Policy(text, roles=self.roles, attributes=self.attributes, servers=self.servers,
                                identities=identities, issuers=self.issuers)
        described = [[name, d.api.described] for name, d in sorted(self.servers.items()) if d.api]
        # Names exactly these settings, the rules and API descriptions they point at included.
        self.mark = hashlib.sha256(json.dumps([config, rules_text, described], sort_keys=True).encode()).hexdigest()

    def changes(self, new):
        """What another version of the settings would change, by name. No address and no key."""
        def named(old, new):
            return {word: names for word, names in (
                ("added", sorted(new.keys() - old.keys())), ("removed", sorted(old.keys() - new.keys())),
                ("changed", sorted(k for k in old.keys() & new.keys() if old[k] != new[k]))) if names}

        def servers(settings):
            raw = settings.config.get("servers", {})
            return {k: (raw[k], d, d.api and d.api.described) for k, d in settings.servers.items()}

        apart = ("servers", "identities")
        other = {k for k in self.config.keys() | new.config.keys()
                 if k not in apart and self.config.get(k) != new.config.get(k)}
        if (self.rules and self.rules.text) != (new.rules and new.rules.text):
            other.add("policy_file")
        return {"servers": named(servers(self), servers(new)),
                "agents": named(self.config.get("identities", {}), new.config.get("identities", {})),
                "other": sorted(other)}

    def local(self, name):
        """A caller for a configured identity, as the permission check builds one."""
        return Caller("agent", "agent", None, name, entity=name)

    def entitled(self, raw_roles, raw_attributes):
        """Roles and attributes for a credential, checked against what the configuration declares."""
        if (not isinstance(raw_roles, list) or len(set(map(str, raw_roles))) != len(raw_roles)
                or not all(role in self.roles for role in raw_roles)):
            raise ValueError("Use only roles the configuration declares, each once.")
        return sorted(raw_roles), typed(self.attributes, raw_attributes)

    def decide(self, actor, kind, server, item, arguments=None):
        """The decision in force, and in log-only mode what the rules would have said."""
        if self.mode == "enforce":
            if kind == "handoff" and item not in self.inboxes:
                return _NOT_GRANTED, None
            if kind in ("tool", "prompt") and not _TOOL.fullmatch(item):
                # A name the record cannot carry is never delivered, whatever the rules say.
                return Decision(False, "not_granted"), None
            return self.rules.decide(actor, kind, server, item, arguments), None
        target = item if kind == "handoff" else server + "/" + item
        listed = _GRANTED if actor.identity and self.permits(actor.identity, kind, target) else _NOT_GRANTED
        would = None
        if self.mode == "log_only" and (kind == "handoff" or server in self.servers):
            would = self.rules.decide(actor, kind, server, item, arguments)
        return listed, would

    def reach(self, actor, server):
        """What a caller may be shown on a server, for each family. Empty means no access."""
        if self.mode == "enforce":
            if server not in self.servers:
                return {family: () for family in _KINDS}
            return {family: _Shown(self.rules, actor, kind, server) if self.rules.possible(actor, kind, server) else ()
                    for family, kind in _KINDS.items()}
        return {family: {g.split("/", 1)[1] for g in policies.get(actor.identity, ()) if g.startswith(server + "/")}
                for family, policies in self.grants.items()}

    def server_rows(self):
        """What an operator needs to know about each tool server. No address and no key."""
        return [dict(id=name, transport=d.transport, local=d.local, encrypted=d.encrypted, timeout_seconds=d.timeout,
                     sessions=d.sessions, session_minutes=d.idle / 60 if d.sessions else None,
                     **({"operations": len(d.api.operations), "skipped": d.api.skipped} if d.api else {}))
                for name, d in sorted(self.servers.items())]

    def policy(self, name):
        return dict(id=name, handoffs=sorted(self.handoffs[name]), receives=name in self.inboxes, people=sorted(self.people[name]),
                    **{k: sorted(grants[name]) for k, grants in self.grants.items()})

    def permits(self, name, kind, target):
        return target in (self.handoffs if kind == "handoff" else self.grants[kind + "s"]).get(name, ())


# The settings a request started under. It keeps them to its end, whatever is applied meanwhile.
_HELD: ContextVar[Settings | None] = ContextVar("agent_settings", default=None)


class AgentGateway:
    def __init__(self, config, authenticated, audit_enabled, source=None):
        self.proven = (authenticated, audit_enabled)
        self.current = Settings(config, *self.proven)
        self.source = source            # reads the settings as they are written now
        self.applying = asyncio.Lock()
        self.sessions = Sessions(self.current.per_agent)
        self.processes = Processes()
        self.connections = {}
        self.prefix = PREFIX
        self.transport = None
        self.keys_transport = None
        self.resolve = resolve
        self.differences = 0

    def __getattr__(self, name):
        # Only for what is not the gateway's own: the settings answer.
        if name in ("current", "proven"):
            raise AttributeError(name)
        return getattr(_HELD.get() or self.current, name)

    async def apply(self, new):
        """Put new settings in force for every request from here on. Calls in flight finish under the old ones."""
        self.current, self.sessions.per_agent = new, new.per_agent
        for session in list(self.sessions.open.values()):
            actor = session.actor
            known = actor.name in new.tools if actor.issuer == ISSUER else actor.issuer in new.issuers
            if not new.enabled or not known or new.servers.get(session.server) != session.delivery_to:
                await self.sessions.end(session, "settings")
        self.processes.keep(new.servers)

    def summary(self):
        """How access is decided, for the operator's page. No rule text and no key."""
        return {"mode": self.mode, "rules": self.rules.rules if self.rules else [],
                "roles": list(self.roles), "attributes": self.attributes,
                "issuers": [issuer.summary() for issuer in self.issuers.values()],
                "differences": self.differences}

    async def close(self):
        """Shutdown: end the sessions kept with tool servers, and the ones the gateway started."""
        await self.sessions.close()
        await self.processes.close()
        for shared in self.connections.values():
            await shared.end()
        self.connections.clear()

    def wire(self, destination):
        """The connections to a destination. A test puts its own transport in place."""
        if self.transport is not None:
            return self.transport
        if destination.url not in self.connections:
            self.connections[destination.url] = Shared()
        return self.connections[destination.url]

    def carrier(self, server, destination, owner, guard):
        """What takes one call to a tool server or an inbox."""
        if destination.command:
            return Pipe(self.processes.take(server, owner, destination), guard)
        return (ApiCall if destination.api else Delivery)(destination, guard, self.wire(destination))

    def install(self, app, require, audit, leader, recorder=None, run_stopped=None, shield=None, own_keys=(), signin=None):
        def record(request, actor, server, kind, item, arguments, marks, ref=None):
            # The tool column is plain data that survives metadata-only capture.
            # A resource address may carry private path segments, so it is content instead.
            tool = item if kind != "resource" and _TOOL.fullmatch(item) else None
            return recorder and recorder.start(actor, server, kind, item, tool, arguments, marks, ref)

        async def admin(request):
            actor = await require(request, ROLE_ADMIN)
            if actor.projects is not None:
                raise HTTPException(403, "Agent management requires fleet access.")
            return actor

        def own_inbox_key(settings):
            if settings.inbox and settings.inbox.key.decode() in own_keys:
                raise ValueError("Use a dedicated handoff encryption key.")
            return settings

        own_inbox_key(self.current)
        challenge = agent_signin.install(app, self, audit=audit, **signin) if signin else lambda *_, **__: None

        @app.post("/api/agents/reload")
        async def reload(request: Request):
            """Read the settings again. Without `apply`, say what would change. With it, put exactly those in force."""
            actor = await admin(request)
            data = await _body(request)
            if data.keys() - {"apply"} or ("apply" in data and not isinstance(data["apply"], str)):
                raise HTTPException(400, "Send nothing to look, or apply with the mark you were shown.")
            if self.source is None:
                raise HTTPException(409, "This ledger was started without a settings file it can read again.")
            async with self.applying:
                try:
                    new = own_inbox_key(await asyncio.to_thread(lambda: Settings(self.source(), *self.proven)))
                except (ValueError, OSError) as error:
                    # The settings in force stay as they are.
                    raise HTTPException(400, f"Nothing was changed. {error}") from None
                changes = self.current.changes(new)
                answer = {"mark": new.mark, "changes": changes, "applied": False}
                if "apply" not in data:
                    return JSONResponse(answer, headers=_PRIVATE)
                if data["apply"] != new.mark:
                    raise HTTPException(409, "The settings changed again since you looked. Look at them once more.")
                await audit(actor, request, "agent_settings_apply", new.mark[:16], json.dumps(changes), required=True)
                await self.apply(new)
            return JSONResponse(dict(answer, applied=True), headers=_PRIVATE)

        async def identify(request):
            if _HELD.get() is None:
                _HELD.set(self.current)
            if not self.enabled:
                raise HTTPException(404, "Agent execution is disabled.")
            if "origin" in request.headers or request.url.query:
                raise HTTPException(403, "Use a server client without an Origin or query string.")
            headers = request.headers.getlist("authorization")
            raw = headers[0].split() if len(headers) == 1 else []
            if len(raw) != 2 or raw[0].lower() != "bearer":
                raise HTTPException(401, "An agent bearer credential is required.", headers=challenge(request))
            if not raw[1].startswith(PREFIX):
                return await vouched(request, raw[1])
            card = await app.state.store.get_token_by_hash(hash_token(raw[1]))
            if (not card or card["role"] != "agent" or card.get("revoked_at") is not None or card.get("person_removed_at")
                    or (card.get("expires_at") or 0) <= time.time() or card["name"] not in self.tools
                    or (signed_in(card) and not still_allowed(self, card))):
                await audit(None, request, "agent_rejected", actor_source="rejected")
                if card and signed_in(card):
                    # Its program can ask the person to sign in again.
                    raise HTTPException(401, "This sign-in has ended.", headers=challenge(request, stale=True))
                raise HTTPException(403, "Invalid, disabled or expired agent.")
            roles, attributes = stored_entitlements(card)
            return Caller("agent", "agent", card["token_id"], card["name"], roles=roles, attributes=attributes,
                          entity=card["name"], expires=card["expires_at"], person_id=card.get("person_id"),
                          person=name_of(card) or "")

        def stored_entitlements(card):
            """What a credential was issued with, less anything the configuration no longer declares."""
            try:
                kept = json.loads(card.get("entitlements") or "{}")
                roles = tuple(sorted(role for role in kept.get("roles", []) if role in self.roles))
                attributes = typed(self.attributes, {k: v for k, v in kept.get("attributes", {}).items()
                                                     if k in self.attributes})
            except (ValueError, AttributeError, TypeError):
                return (), {}
            return roles, attributes

        async def vouched(request, token):
            """A caller an identity service vouches for, from a signed token."""
            parsed = unverified(token) if self.issuers else None
            if parsed is None:
                raise HTTPException(401, "An agent bearer credential is required.", headers=challenge(request))
            header, claims = parsed
            issuer = next((i for i in self.issuers.values() if i.issuer == claims.get("iss")), None)
            try:
                if issuer is None:
                    raise TokenError("the issuer is not one this ledger trusts")
                subject, roles = await issuer.verify(token, header, claims, self.keys_transport)
                attributes = typed(self.attributes, {k: claims[k] for k in self.attributes if k in claims})
            except (TokenError, ValueError) as error:
                # The caller learns nothing about why. The operator's log does.
                logger.warning("Agent token refused: %s", error)
                await audit(None, request, "agent_rejected", issuer.name if issuer else None,
                            actor_source="rejected")
                raise HTTPException(403, "Invalid, disabled or expired agent.") from None
            serial = claims.get("jti")
            return Caller("agent", "agent", serial if isinstance(serial, str) and _JTI.fullmatch(serial) else None,
                          subject, issuer=issuer.name, roles=tuple(sorted(set(roles) & set(self.roles))),
                          attributes=attributes, entity=issuer.name + ":" + subject)

        async def differs(request, actor, target, listed, would):
            """Log-only mode: the lists decided, and the rules would have decided otherwise."""
            if would is None or would.allowed == listed.allowed:
                return
            self.differences += 1
            await audit(actor, request, "agent_policy_differs", target, " ".join(filter(None, [
                actor.ref(would), "lists=" + ("allow" if listed.allowed else "refuse"),
                "rules_would=" + ("allow" if would.allowed else "refuse"), would.reason and "reason=" + would.reason])))

        async def session_ended(session, reason, by, request):
            """Every ending is written down, whoever caused it."""
            await audit(by or session.actor, request or _NoRequest, "agent_session_close", session.server,
                        " ".join(filter(None, [session.actor.ref(), "session=" + session.ref, "reason=" + reason,
                                               by and "agent=" + session.actor.entity,
                                               "calls=" + str(session.calls)])))

        self.sessions.ended = session_ended

        async def sessions_due(held):
            """Which open sessions should end now, and why. A call in flight is left to finish."""
            now, due = time.time(), []
            cards = None
            if any(s.actor.issuer == ISSUER for s in held):
                cards = {row["token_id"]: row for row in await app.state.store.list_tokens()}
            for session in held:
                card = cards.get(session.actor.token_id) if session.actor.issuer == ISSUER else None
                if app.state.calls_stopped:
                    due.append((session, "stop"))
                elif session.actor.issuer == ISSUER and (
                        card is None or card.get("revoked_at") is not None or card.get("person_removed_at") or (card.get("expires_at") or 0) <= now):
                    due.append((session, "credential"))
                elif not session.lock.locked() and now - session.used > session.idle:
                    due.append((session, "idle"))
            return due

        @app.delete("/api/agents/sessions/{ref}")
        async def close_session(request: Request, ref: str):
            actor = await admin(request)
            session = self.sessions.by_ref(ref)
            if session is None:
                raise HTTPException(404, "No open session with that reference.")
            await self.sessions.end(session, "operator", by=actor, request=request)
            return JSONResponse({"closed": True}, headers=_PRIVATE)

        @app.get("/api/agents")
        async def registry(request: Request):
            await admin(request)
            credentials = []
            if self.enabled:
                now = time.time()
                for row in await app.state.store.list_tokens():
                    if row["role"] == "agent" and row["revoked_at"] is None and (row["expires_at"] or 0) > now:
                        roles, attributes = stored_entitlements(row)
                        credentials.append({"agent": row["name"], "token_id": row["token_id"],
                                            "expires_at": row["expires_at"], "roles": list(roles),
                                            "attributes": attributes, "person_id": row.get("person_id"),
                                            "person": name_of(row), "program": signed_in(row)})
            return JSONResponse({"agents": [self.policy(name) for name in sorted(self.tools)],
                                 "servers": self.server_rows(), "policy": self.summary(),
                                 "sessions": self.sessions.rows(), "sessions_per_agent": self.sessions.per_agent,
                                 "tool_changes": await self.pins.pending(app.state.store),
                                 "pin_tools": self.pins.default, "limits": self.limits.rules,
                                 "credentials": credentials, "enabled": self.enabled,
                                 "preview_only": self.preview, "can_reload": self.source is not None}, headers=_PRIVATE)

        @app.post("/api/agents/tools/accept")
        async def accept_tool(request: Request):
            """An operator accepts a changed tool definition: exactly the one they were shown."""
            actor = await admin(request)
            data = await _body(request)
            if data.keys() != {"server", "tool", "hash"} or not all(isinstance(v, str) for v in data.values()):
                raise HTTPException(400, "Name the server, the tool and the hash of the definition you accept.")
            await audit(actor, request, "agent_tool_accept", data["server"] + "/" + data["tool"][:256],
                        "sha256=" + data["hash"][:64], required=True)
            if not await self.pins.accept(app.state.store, data["server"], data["tool"], data["hash"]):
                raise HTTPException(409, "That definition is not waiting any more. Look at it again.")
            return JSONResponse({"accepted": True}, headers=_PRIVATE)

        @app.post("/api/agents/{name}/preview")
        async def preview(request: Request, name: str):
            await admin(request)
            data = await _body(request)
            return await checked(dict(data, agent=name))

        @app.post("/api/agents/check")
        async def check(request: Request):
            await admin(request)
            return await checked(await _body(request))

        async def checked(data):
            """Would this caller be allowed? Nothing is sent, and nothing is recorded."""
            kind, target, name, issuer = data.get("kind"), data.get("target"), data.get("agent"), data.get("issuer")
            arguments = data.get("arguments", {})
            if (data.keys() - {"agent", "issuer", "kind", "target", "roles", "attributes", "arguments"}
                    or not isinstance(kind, str) or kind not in ACTIONS or not isinstance(target, str) or not target or len(target) > 1200
                    or not isinstance(name, str) or not name or len(name) > 256 or not isinstance(arguments, dict)
                    or (issuer is None and name not in self.tools) or (issuer is not None and (not isinstance(issuer, str) or issuer not in self.issuers))):
                raise HTTPException(400, "Choose a registered agent, action and target.")
            try:
                roles, attributes = self.entitled(data.get("roles", []), data.get("attributes", {}))
            except ValueError as error:
                raise HTTPException(400, str(error)) from None
            actor = Caller("agent", "agent", None, name, issuer=issuer or ISSUER, roles=tuple(roles),
                           attributes=attributes, entity=(issuer + ":" + name) if issuer else name)
            server, _, item = ("", "", target) if kind == "handoff" else target.partition("/")
            if kind != "handoff" and (not item or (self.mode == "enforce" and server not in self.servers)):
                decision, would = _NOT_GRANTED if self.mode != "enforce" else Decision(False, "not_granted"), None
            else:
                decision, would = self.decide(actor, kind, server, item, arguments)
            answer = {"allowed": decision.allowed, "stopped": bool(app.state.calls_stopped), "mode": self.mode,
                      "reason": decision.reason, "rules": list(decision.rules), "errors": list(decision.errors)}
            if would is not None:
                answer["rules_would"] = {"allowed": would.allowed, "reason": would.reason,
                                         "rules": list(would.rules), "errors": list(would.errors)}
            return JSONResponse(answer, headers=_PRIVATE)

        @app.post("/api/agents/{name}/credentials")
        async def issue(request: Request, name: str):
            actor = await admin(request)
            if not self.enabled or name not in self.tools:
                raise HTTPException(404, "No executable agent with that ID.")
            data = await _body(request)
            hours = data.get("hours", 24)
            if data.keys() - {"hours", "roles", "attributes", "person_id"} or type(hours) is not int or not 1 <= hours <= 720:
                raise HTTPException(400, "Choose an expiry from 1 to 720 hours.")
            try:
                # Fixed for the life of the credential. A change means a new credential.
                roles, attributes = self.entitled(data.get("roles", []), data.get("attributes", {}))
            except ValueError as error:
                raise HTTPException(400, str(error)) from None
            person_id = await owner(app.state.store, data.get("person_id"))
            now = time.time()
            token_id, raw = str(uuid.uuid4()), PREFIX + secrets.token_urlsafe(32)
            expires = now + hours * 3600
            carried = {"roles": roles, "attributes": attributes} if roles or attributes else None
            await audit(actor, request, "agent_credential_issue", name, " ".join(filter(None, [
                token_id, person_id and "person=" + person_id, roles and "roles=" + ",".join(roles),
                attributes and "attributes=" + ",".join(sorted(attributes))])), required=True)
            await app.state.store.create_token(token_id, name, hash_token(raw), "agent", now, expires,
                                               entitlements=carried and json.dumps(carried), person_id=person_id)
            return JSONResponse(dict(token=raw, token_id=token_id, agent=name, expires_at=expires, roles=roles,
                                     attributes=attributes, person_id=person_id), status_code=201, headers=_PRIVATE)

        @app.get("/agents/me")
        async def me(request: Request):
            actor = await identify(request)
            listed = self.policy(actor.identity) if actor.identity else {"id": actor.entity or actor.name}
            return JSONResponse(dict(listed, issuer=actor.issuer, roles=list(actor.roles),
                                     attributes=actor.attributes, policy_mode=self.mode), headers=_PRIVATE)

        async def check_dispatch(request, actor, generation):
            current = await identify(request)
            if current != actor or app.state.calls_stopped or generation != app.state.stop_generation:
                raise HTTPException(403, "Agent dispatch stopped.")

        async def dispatch(request, actor, kind, target, destination, operation, row=None, run_id=None,
                           decision=None, session=None, notes=None):
            generation = app.state.stop_generation
            if app.state.calls_stopped:
                await audit(actor, request, "agent_stopped", target, actor.ref())
                if row:
                    await row.refuse("stopped", "operator_stop")
                raise HTTPException(403, "Operator stop is active.")
            if run_id and run_stopped and await run_stopped(run_id):
                # The same switch that refuses this run's model calls.
                await audit(actor, request, "agent_stopped", target, actor.ref())
                if row:
                    await row.refuse("stopped", "run_stopped")
                raise HTTPException(403, "This run is stopped by the operator.")
            await audit(actor, request, "agent_" + kind, target, actor.ref(decision), required=True)
            if row:
                await row.open()

            async def guard(outbound):
                if leader:
                    await leader.before_dispatch(outbound)
                await check_dispatch(request, actor, generation)

            async def send():
                if session is None:
                    delivery = self.carrier(target.partition("/")[0], destination, actor.entity or actor.name, guard)
                    async with delivery.client:
                        await delivery.confine(self.resolve, self.networks)
                        value = await operation(delivery)
                else:
                    # The kept session with the tool server. This call's own check guards every request it makes.
                    async with session.lock:
                        if session.closed:
                            raise SessionLost
                        session.guard = guard
                        try:
                            await session.delivery.confine(self.resolve, self.networks)
                            value = await operation(session.delivery)
                        finally:
                            session.guard = None
                            session.calls += 1
                            session.used = time.time()
                json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
                return value

            try:
                result = await asyncio.wait_for(send(), timeout=destination.timeout)
            except SessionLost:
                # The gateway never repeats a call by itself. The client starts a new session.
                gone = session.closed
                # Ended here while this call waited its turn, or dropped by the tool server.
                await audit(actor, request, "agent_session_refused" if gone else "agent_session_lost", target,
                            " ".join(filter(None, [actor.ref(), "session=" + session.ref,
                                                   gone and "reason=no_such_session"])))
                if row:
                    await row.close("failed", "session_ended" if gone else "session_lost")
                await self.sessions.end(session, "lost", tell=False)
                raise HTTPException(404, "The session has ended. Start a new one.") from None
            except HTTPException:
                await audit(actor, request, "agent_interrupted", target, actor.ref())
                if row:
                    await row.close("stopped", "interrupted")
                raise
            except NotLocal:
                # Nothing was sent: the name no longer points at this machine or its private network.
                await audit(actor, request, "agent_destination_refused", target, actor.ref())
                if row:
                    await row.close("failed", "destination_not_local")
                if session:
                    await self.sessions.end(session, "not_local", tell=False)
                raise HTTPException(502, "Nothing was sent. The local destination is not at a local address.") from None
            except Withheld:
                await audit(actor, request, "agent_delivered", target, actor.ref())
                if row:
                    await row.close("tool_error", "withheld")
                raise
            except Rejected:
                # A confirmed answer: the tool server read the call and did not run it.
                await audit(actor, request, "agent_tool_error", target, actor.ref())
                if row:
                    await row.close("tool_error", "rejected_arguments")
                raise
            except (DeliveryError, httpx.HTTPError, asyncio.TimeoutError, ValueError, RecursionError):
                await audit(actor, request, "agent_delivery_failed", target, actor.ref())
                if row:
                    await row.close("failed", "no_confirmed_result")
                raise HTTPException(502, "No confirmed result. Check delivery before retrying.") from None
            failed = bool(result and result.get("isError"))
            await audit(actor, request, "agent_tool_error" if failed else "agent_delivered", target, actor.ref())
            if row:
                await row.close("tool_error" if failed else "delivered", (notes or {}).get("reason"), result)
            return result

        @app.post("/agents/handoff/{recipient}")
        async def handoff(request: Request, recipient: str):
            actor = await identify(request)
            receipt = await deliver(request, recipient, actor, await _body(request),
                                    request.headers.get("idempotency-key"))
            return JSONResponse(receipt, status_code=202, headers=_PRIVATE)

        async def deliver(request, recipient, actor, data, key):
            generation = app.state.stop_generation
            decision, would = self.decide(actor, "handoff", None, recipient)
            await differs(request, actor, recipient if _ID.fullmatch(recipient) else None, decision, would)
            if not decision.allowed:
                await audit(actor, request, "agent_handoff_denied", recipient if _ID.fullmatch(recipient) else None,
                            actor.ref(decision))
                raise HTTPException(403, "This handoff is not permitted.")
            if (set(data) != {"message"} or not isinstance(data["message"], str)
                    or not data["message"].strip() or len(data["message"]) > 16000):
                raise HTTPException(400, "Send one message with at most 16,000 characters.")
            # A caller from an identity service is named with its issuer, so it can never pass for a local identity.
            envelope = {"id": str(uuid.uuid4()), "from": actor.entity, "to": recipient, "message": data["message"]}
            if recipient in self.queued:
                if app.state.calls_stopped:
                    raise HTTPException(403, "Operator stop is active.")
                await audit(actor, request, "agent_enqueue", recipient, actor.ref(decision), required=True)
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

            await dispatch(request, actor, "handoff", recipient, self.inboxes[recipient], transfer, decision=decision)
            return {"id": envelope["id"], "recipient": recipient}

        from . import a2a
        a2a.install(app, self, identify, audit, deliver)

        @app.post("/agents/inbox/claim")
        async def claim(request: Request):
            generation = app.state.stop_generation
            actor = await identify(request)
            if actor.identity not in self.queued or app.state.calls_stopped:
                raise HTTPException(403, "Inbox unavailable.")
            # With a policy file a handoff is checked when it is sent. The queue holds only what was permitted then.
            senders = None if self.mode == "enforce" else sorted(
                name for name, peers in self.handoffs.items() if actor.name in peers)
            await audit(actor, request, "agent_claim", actor.name, actor.token_id, required=True)
            await check_dispatch(request, actor, generation)
            delivery = await self.inbox.claim(app.state.store, actor.name, senders)
            return JSONResponse({"delivery": delivery}, headers=_PRIVATE)

        @app.post("/agents/inbox/{ref}/ack")
        async def acknowledge(request: Request, ref: str):
            actor = await identify(request)
            if actor.identity not in self.queued or not re.fullmatch("[0-9a-f]{64}", ref):
                raise HTTPException(403, "Inbox unavailable.")
            lease = (await _body(request)).get("lease")
            await audit(actor, request, "agent_ack", ref, actor.token_id, required=True)
            await identify(request)
            await self.inbox.ack(app.state.store, actor.name, ref, lease)
            return {"acknowledged": True}

        async def server_denied(request, actor, server, body=None):
            """No access to a tool server at all. Written down, with the call that was attempted if there is one."""
            await audit(actor, request, "agent_server_denied", server if _ID.fullmatch(server) else None, actor.ref())
            if not _ID.fullmatch(server):
                return
            # Best effort: say what was attempted. The refusal does not depend on it.
            with suppress(HTTPException, ValueError):
                attempt = _named_call(await _body(request) if body is None else body)
                if attempt and recorder:
                    row = record(request, actor, server, *attempt, labels(request.headers))
                    row.decided(_NOT_GRANTED if self.mode != "enforce" else Decision(False, "not_granted"))
                    await row.refuse("denied", "no_server_access")
                if attempt and self.mode == "log_only" and server in self.servers:
                    kind, item, arguments = attempt
                    await differs(request, actor, server, _NOT_GRANTED,
                                  self.rules.decide(actor, kind, server, item, arguments))

        async def message(request):
            """One JSON-RPC request from a caller: its body, or the finished answer to something else."""
            if request.headers.get("mcp-protocol-version", VERSION) not in SERVED:
                raise HTTPException(400, "Unsupported protocol version.")
            body = await _body(request)
            if (body.get("jsonrpc") != "2.0" or not isinstance(body.get("params", {}), dict)
                    or not isinstance(body.get("method"), str)):
                return None, JSONResponse(_err(None, -32600, "Invalid request"), status_code=400)
            if body["method"].startswith("notifications/") and "id" not in body:
                return None, Response(status_code=202)
            if type(body.get("id")) not in (str, int):
                return None, JSONResponse(_err(None, -32600, "A request ID is required"), status_code=400)
            return body, None

        def greeting(body, capabilities, **more):
            asked = body.get("params", {}).get("protocolVersion")
            return _ok(body["id"], {"protocolVersion": asked if asked in SERVED else VERSION,
                                    "capabilities": capabilities,
                                    "serverInfo": {"name": "agenticledger", "version": "1"}, **more})

        async def open_session(request, actor, server):
            """A session of the gateway's own, with one at the tool server behind it."""
            if app.state.calls_stopped:
                raise HTTPException(403, "Operator stop is active.")
            try:
                session = self.sessions.start(actor, server, self.servers[server],
                                              self.wire(self.servers[server]))
            except Full:
                await audit(actor, request, "agent_session_refused", server, " ".join(filter(None, [
                    actor.ref(), "reason=limit"])))
                raise HTTPException(429, "Too many open sessions. Close one, then start again.") from None
            try:
                await audit(actor, request, "agent_session_open", server, " ".join(filter(None, [
                    actor.ref(), "session=" + session.ref])), required=True)
            except BaseException:
                self.sessions.open.pop(session.id, None)
                raise
            self.sessions.watch(sessions_due)
            return session

        def offered(actor, server, grants):
            """What a caller may use on a server, and the resource templates it may expand there."""
            capabilities = {k: {} for k, values in grants.items() if values}
            templates = self.templates.get(actor.identity, {}).get(server, {})
            if templates:
                capabilities["completions"] = {}
            return capabilities, templates

        async def pinned(request, actor, server, definitions, result):
            """A fresh tool list, compared with the definitions already accepted."""
            holds = self.pins.mode(server) == "block"
            try:
                waiting, news = await self.pins.check(app.state.store, server, definitions)
            except Exception:
                logger.warning("Tool definitions of %s could not be compared", server.replace("\n", " ").replace("\r", " "),
                               exc_info=True)
                if holds:
                    raise HTTPException(503, "The tool definitions could not be checked.") from None
                return result
            for tool, action, reason in news:
                await audit(actor, request, action, server + "/" + tool[:256], reason and "reason=" + reason)
            return {"tools": [t for t in result["tools"] if t["name"] not in waiting]} if holds else result

        async def tool_checks(request, actor, server, item, arguments, target, row, marks):
            """What can still stop a permitted tool call, or answer it without sending it."""
            agent = actor.entity or actor.name
            if held := await self.pins.holds(app.state.store, server, item):
                await audit(actor, request, "agent_tool_denied", target, actor.ref(Decision(False, held)))
                if row:
                    await row.refuse("denied", held)
                return _err(None, -32003, "This tool has changed and waits for an operator to accept it."
                            if held == "tool_changed" else
                            "This tool's definition has not been checked yet. List the tools, then call it again.")
            kinds = shield.arguments(arguments) if shield else []
            if kinds:
                refused = shield.mode == "enforce"
                await audit(actor, request, "agent_guardrail", target,
                            f"arguments {'refused' if refused else 'found'} {','.join(kinds)}")
                if refused:
                    if row:
                        row.hide(shield.masked(arguments, free=True))
                        await row.refuse("denied", "sensitive_arguments")
                    return _ok(None, {"isError": True, "content": [{"type": "text", "text": (
                        f"Not sent. The arguments hold {', '.join(kinds)}, which may not be sent to a tool.")}]})
            source = request.headers.get("x-agenticledger-rehearse")
            if source is not None and not app.state.calls_stopped:
                found = recorder and await recorded(app.state.store, source, marks["session_id"], agent, actor.issuer,
                                                    server, item, arguments, recorder)
                await audit(actor, request, "agent_rehearsed", target, actor.ref())
                if row:
                    await row.answered(found)
                return _ok(None, found or {"content": [{"type": "text", "text": REASONS["no_recording"]}],
                                           "isError": True})
            try:
                await self.limits.take(app.state.store, agent, server, item, arguments)
            except Over as over:
                await audit(actor, request, "agent_tool_limited", target, " ".join(filter(None, [
                    actor.ref(), "reason=" + over.reason])))
                if row:
                    await row.refuse("denied", over.reason)
                # A result, so that the model itself reads it and stops trying.
                return _ok(None, {"isError": True, "content": [{"type": "text", "text": (
                    f"Not sent. The limit is {over.text}. It starts again in {over.seconds} seconds.")}]})
            except Exception:
                logger.warning("A tool limit could not be checked", exc_info=True)
                if row:
                    await row.refuse("failed", "limit_unavailable")
                raise HTTPException(503, REASONS["limit_unavailable"]) from None
            return None

        async def answer(request, actor, server, grants, body, session=None, opener=None):
            """One request for one tool server: decided, audited, recorded and delivered. Returns the JSON-RPC answer.

            Both addresses come through here, so a call is treated the same whichever one it used.
            """
            ref, method, params = body["id"], body["method"], body.get("params", {})
            capabilities, templates = offered(actor, server, grants)
            if method == "resources/templates/list" and "resources" in capabilities:
                return _ok(ref, {"resourceTemplates": [{"name": key, "uriTemplate": key} for key in sorted(templates)]})
            if method == "completion/complete" and templates:
                resource, arg = params.get("ref"), params.get("argument")
                if (not isinstance(resource, dict) or resource.get("type") != "ref/resource"
                        or not isinstance(resource.get("uri"), str) or not isinstance(arg, dict)
                        or arg.get("name") != "id" or not isinstance(arg.get("value"), str)):
                    return _err(ref, -32602, "Expected a resource template and id prefix.")
                allowed = templates.get(resource["uri"])
                if allowed is None:
                    return _err(ref, -32003, "Access denied.")
                matches = [v for v in allowed if v.startswith(arg["value"])]
                return _ok(ref, {"completion": {"values": matches[:100], "total": len(matches),
                                                "hasMore": len(matches) > 100}})
            family = method.partition("/")[0]
            if family not in _VERBS or family not in capabilities or method not in (
                    family + "/list", family + "/" + _VERBS[family]):
                return _err(ref, -32601, "Unsupported method")
            item, target, kind, row, decision = None, server, "discover", None, None
            arguments = params.get("arguments", {})
            try:
                marks = labels(request.headers)
            except ValueError as header:
                raise HTTPException(400, f"{header} must be at most 256 printable characters.") from None
            if method != family + "/list":
                item = params.get("uri" if family == "resources" else "name")
                if (not isinstance(item, str) or not item or not isinstance(arguments, dict)
                        or (family == "prompts" and not all(isinstance(v, str) for v in arguments.values()))):
                    return _err(ref, -32602, "Invalid MCP parameters.")
                kind = family[:-1]
                # Resource URIs may contain sensitive path segments. Keep them out of the audit trail.
                target = server + "/" + item if family != "resources" and _TOOL.fullmatch(item) else server
                row = record(request, actor, server, kind, item, arguments, marks, ref)
                if row and session:
                    # A call refused inside a session still names the session it was made in.
                    row.within(session.ref)
                decision, would = self.decide(actor, kind, server, item, arguments)
                if row:
                    row.decided(decision)
                await differs(request, actor, target, decision, would)
                if not decision.allowed:
                    # The caller is never told which rule refused it, so it cannot probe the policy.
                    await audit(actor, request, "agent_" + kind + "_denied", target, actor.ref(decision))
                    if row:
                        await row.refuse("denied", decision.reason)
                    return _err(ref, -32003, "Access denied.")
                if kind != "tool" and "x-agenticledger-rehearse" in request.headers:
                    # Only tool calls can be rehearsed. A rehearsal still sends nothing.
                    await audit(actor, request, "agent_rehearsed", target, actor.ref())
                    if row:
                        await row.answered(None)
                    return _err(ref, _FAILED, "Nothing was sent. A rehearsal only answers tool calls.")
                if kind == "tool":
                    refusal = await tool_checks(request, actor, server, item, arguments, target, row, marks)
                    if refusal is not None:
                        return dict(refusal, id=ref)
            if self.servers[server].sessions and session is None:
                if opener is None:
                    # Unknown, ended, or another caller's. The answer is the same, so an ID cannot be probed.
                    await audit(actor, request, "agent_session_refused", target, " ".join(filter(None, [
                        actor.ref(), "reason=no_such_session"])))
                    if row:
                        await row.refuse("failed", "session_ended")
                    raise HTTPException(404, "The session has ended. Start a new one.")
                try:
                    session = await opener()
                except HTTPException as error:
                    if row:
                        await row.refuse(*{404: ("failed", "session_ended"), 429: ("failed", "session_limit")}.get(
                            error.status_code, ("stopped", "operator_stop")))
                    raise
                if row:
                    row.within(session.ref)
            listed, notes = [], {}

            async def operation(delivery):
                once = delivery.within if session else delivery.mcp
                value = await once(grants[family], item, arguments, family)
                listed.extend(delivery.definitions)
                return value if item is None or shield is None else await looked_over(value)

            async def looked_over(value):
                """The answer after the guardrails: as it came, masked, or withheld. The record keeps the same."""
                passed, kinds, withheld = shield.result(value)
                if kinds:
                    what = "withheld" if withheld else "masked" if passed is not value else "found"
                    await audit(actor, request, "agent_guardrail", target, f"{what} {','.join(kinds)}")
                    if what != "found":
                        notes["reason"] = what
                if not withheld:
                    return passed
                if family != "tools":
                    raise Withheld
                return {"content": [{"type": "text", "text": REASONS["withheld"]}], "isError": True}

            try:
                result = await dispatch(request, actor, kind, target, self.servers[server], operation,
                                        row, marks["run_id"], decision, session, notes)
            except Rejected as refusal:
                return _err(ref, -32602, refusal.message or "The tool server refused the arguments.")
            except Withheld:
                return _err(ref, _FAILED, REASONS["withheld"])
            if method == "tools/list" and self.pins.mode(server) != "off":
                result = await pinned(request, actor, server, listed, result)
            return _ok(ref, result)

        @app.get("/agents/mcp/{server}")
        async def no_stream(server: str):
            keeps = server in self.servers and self.servers[server].sessions
            return Response(status_code=405, headers={"Allow": "POST, DELETE" if keeps else "POST"})

        @app.delete("/agents/mcp/{server}")
        async def end_session(request: Request, server: str):
            """The client closes its own session."""
            actor = await identify(request)
            session = self.sessions.find(actor, server, request.headers.get("mcp-session-id"))
            if session is None:
                raise HTTPException(404, "No such session.")
            await self.sessions.end(session, "client", request=request)
            return Response(status_code=204)

        @app.post("/agents/mcp/{server}")
        async def mcp(request: Request, server: str):
            actor = await identify(request)
            grants = self.reach(actor, server)
            if not any(grants.values()):
                await server_denied(request, actor, server)
                raise HTTPException(403, "No access to that MCP server.")
            body, done = await message(request)
            if done:
                return done
            keeps, session = self.servers[server].sessions, None
            if body["method"] == "initialize":
                hello = greeting(body, offered(actor, server, grants)[0])
                if not keeps:
                    return JSONResponse(hello)
                # The client gets a session ID of the gateway's own. The tool server's ID never leaves the
                # gateway, and this one is never sent to the tool server.
                session = await open_session(request, actor, server)
                return JSONResponse(hello, headers={**_PRIVATE, "Mcp-Session-Id": session.id})
            if keeps:
                presented = request.headers.get("mcp-session-id")
                session = self.sessions.find(actor, server, presented)
                if session is None and presented is None and body["method"] != "ping":
                    raise HTTPException(400, "This server keeps sessions. Send initialize first, then send the "
                                             "Mcp-Session-Id it returns with every request.")
            if body["method"] == "ping":
                return JSONResponse(_ok(body["id"], {}))
            return JSONResponse(await answer(request, actor, server, grants, body, session), headers=_PRIVATE)

        # Every tool server the caller may use, at one address.

        @app.get("/agents/mcp")
        async def no_shared_stream():
            return Response(status_code=405, headers={"Allow": "POST, DELETE"})

        @app.delete("/agents/mcp")
        async def end_shared_session(request: Request):
            actor = await identify(request)
            front = self.sessions.front(actor, request.headers.get("mcp-session-id"))
            if front is None:
                raise HTTPException(404, "No such session.")
            await self.sessions.end_front(front, "client", request=request)
            return Response(status_code=204)

        @app.post("/agents/mcp")
        async def shared(request: Request):
            actor = await identify(request)
            reached = {server: grants for server in sorted(self.servers)
                       if any((grants := self.reach(actor, server)).values())}
            if not reached:
                await audit(actor, request, "agent_server_denied", None, actor.ref())
                raise HTTPException(403, "No access to any MCP server.")
            body, done = await message(request)
            if done:
                return done
            searching = request.headers.get("x-agenticledger-tools", "").lower() == "search"
            ref, method, params = body["id"], body["method"], body.get("params", {})
            presented = request.headers.get("mcp-session-id")
            if method == "initialize":
                capabilities = {}
                for server, grants in reached.items():
                    capabilities |= offered(actor, server, grants)[0]
                hello = greeting(body, capabilities, instructions=(
                    f"Tools and prompts are named server{JOIN}name. The servers here are: {', '.join(reached)}."))
                if not any(self.servers[server].sessions for server in reached):
                    return JSONResponse(hello, headers=_PRIVATE)
                if app.state.calls_stopped:
                    raise HTTPException(403, "Operator stop is active.")
                # One ID for the caller. A session with each server that keeps one is opened when it is first used.
                front = await self.sessions.start_front(actor)
                return JSONResponse(hello, headers={**_PRIVATE, "Mcp-Session-Id": front.id})
            front = self.sessions.front(actor, presented)
            if front is None and presented is not None:
                raise HTTPException(404, "The session has ended. Start a new one.")
            if method == "ping":
                return JSONResponse(_ok(ref, {}))

            async def at(server, inner):
                """The answer from one server. Its own failure is an answer too, not the end of the connection."""
                session = opener = None
                if self.servers[server].sessions:
                    if front is None:
                        raise HTTPException(400, "A server here keeps sessions. Send initialize first, then send the "
                                                 "Mcp-Session-Id it returns with every request.")
                    session = front.inner.get(server)
                    opener = lambda: front.opened(server, lambda: open_session(request, actor, server))  # noqa: E731
                try:
                    return await answer(request, actor, server, reached[server], inner, session, opener)
                except HTTPException as error:
                    kept = front.inner.get(server) if front else None
                    if error.status_code == 404 and kept is not None:
                        # What the session held is gone. The next call opens a new one.
                        if kept is session or kept.closed:
                            del front.inner[server]
                        return _err(ref, _FAILED, f"The session with {server} had ended, so anything it held is gone "
                                                  "and nothing was run. Call again to start a new one.")
                    if error.status_code in (429, 502) or (error.status_code == 503 and method.endswith("/list")):
                        return _err(ref, _FAILED, f"{server}: {error.detail}")
                    raise

            async def listing(method):
                """What every server offers, under names that lead back to it."""
                family = method.partition("/")[0]
                asked = [s for s, grants in reached.items() if grants[family]]
                if not asked:
                    return _err(ref, -32601, "Unsupported method")
                answers = await asyncio.gather(*(at(server, dict(body, method=method, params={})) for server in asked),
                                               return_exceptions=True)
                for one in answers:
                    if isinstance(one, BaseException):
                        raise one
                key, entries, missing = "resourceTemplates" if "templates" in method else family, [], []
                for server, one in zip(asked, answers, strict=True):
                    if "error" in one:
                        missing.append(server)
                        continue
                    for entry in one["result"][key]:
                        if key == "resourceTemplates":
                            entry = dict(entry, name=_shared_uri(server, entry["name"]),
                                         uriTemplate=_shared_uri(server, entry["uriTemplate"]))
                        elif key == "resources":
                            entry = dict(entry, uri=_shared_uri(server, entry["uri"]))
                        else:
                            name = _shared_name(server, entry["name"])
                            if _owner(self.servers, name, family) != (server, entry["name"]):
                                continue    # A call by this name would reach another server, so it is not offered.
                            entry = dict(entry, name=name)
                        entries.append(entry)
                result = {key: entries}
                if missing:
                    # Said out loud: a shorter list must not pass for the whole one.
                    result["_meta"] = {"agenticledger/unavailable": missing}
                return _ok(ref, result)

            if searching and method in ("tools/list", "tools/call") and any(g["tools"] for g in reached.values()):
                # The whole catalog would fill the model's context. Two tools stand in for it.
                if method == "tools/list":
                    return JSONResponse(_ok(ref, {"tools": SEARCH_TOOLS}), headers=_PRIVATE)
                given = params.get("arguments", {})
                if params.get("name") == "find_tools":
                    query, limit = (given.get("query"), given.get("limit", 5)) if isinstance(given, dict) else (None, 5)
                    if not isinstance(query, str) or not 0 < len(query) <= 1000 or type(limit) is not int or not 1 <= limit <= 20:
                        return JSONResponse(_err(ref, -32602, "find_tools takes a query, and a limit from 1 to 20."),
                                            headers=_PRIVATE)
                    offer = (await listing("tools/list")).get("result", {"tools": []})
                    found = {"tools": best_tools(offer["tools"], query, limit), "searched": len(offer["tools"])}
                    if "_meta" in offer:
                        found["unavailable"] = offer["_meta"]["agenticledger/unavailable"]
                    if not found["tools"]:
                        found["note"] = f"No tool fits these words. Try others. The servers are: {', '.join(reached)}."
                    return JSONResponse(_ok(ref, {"content": [{"type": "text", "text": json.dumps(found, ensure_ascii=False)}],
                                                  "structuredContent": found}), headers=_PRIVATE)
                if params.get("name") == "call_tool":
                    # From here on it is an ordinary call of that tool, decided and recorded under its own name.
                    if not isinstance(given, dict) or given.keys() - {"name", "arguments"}:
                        return JSONResponse(_err(ref, -32602, "call_tool takes a name and arguments."), headers=_PRIVATE)
                    params = {"arguments": {}, **given}

            family, _, verb = method.partition("/")
            if method in ("tools/list", "resources/list", "prompts/list", "resources/templates/list"):
                return JSONResponse(await listing(method), headers=_PRIVATE)
            if method == "completion/complete":
                resource = params.get("ref")
                name, family, field_name = resource.get("uri") if isinstance(resource, dict) else None, "resources", "uri"
            elif family in _VERBS and verb == _VERBS[family]:
                field_name = "uri" if family == "resources" else "name"
                name = params.get(field_name)
            else:
                return JSONResponse(_err(ref, -32601, "Unsupported method"), headers=_PRIVATE)
            if not isinstance(name, str) or not name:
                return JSONResponse(_err(ref, -32602, "Invalid MCP parameters."), headers=_PRIVATE)
            server, item = _owner(self.servers, name, family)
            inner = dict(body, params={**params, "ref": {**params["ref"], "uri": item}} if method == "completion/complete"
                         else {**params, field_name: item})
            if server not in reached:
                await server_denied(request, actor, server or "", inner)
                return JSONResponse(_err(ref, -32003, "Access denied."), headers=_PRIVATE)
            reply = await at(server, inner)
            if "error" in reply and reply["error"]["code"] == _FAILED and family == "tools":
                # A result the agent can read and act on, where an error would only reach its client.
                reply = _ok(ref, {"content": [{"type": "text", "text": reply["error"]["message"]}], "isError": True})
            elif "result" in reply and method == "resources/read":
                reply["result"]["contents"] = [dict(row, uri=name) for row in reply["result"]["contents"]]
            elif "result" in reply and method == "tools/call":
                reply["result"]["content"] = _shared_links(server, reply["result"]["content"])
            return JSONResponse(reply, headers=_PRIVATE)

        # Keep misspelled paths and unsupported methods out of the transparent LLM relay.
        @app.api_route("/agents/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
        async def unknown_agent_route(rest: str):
            raise HTTPException(404, "Unknown agent endpoint.")
