"""Entitlements for the agent gateway, written in Cedar.

The gateway asks one question for each call: may this caller take this
action on this target, given these arguments? Cedar answers it. Nothing
that permits means refused, and a rule that forbids beats one that
permits. A rule that could not be evaluated refuses the call too,
because a skipped forbid rule would otherwise forbid nothing.

The rules can read three things and nothing else: the caller (its ID,
roles and attributes, all from a verified credential), the target (its
server and name) and the call's arguments.
"""
import json
import re
from dataclasses import dataclass

NAMESPACE = "Ledger"
ACTIONS = {"tool": "call_tool", "resource": "read_resource", "prompt": "get_prompt", "handoff": "send_handoff"}
TARGETS = {"tool": "Tool", "resource": "Resource", "prompt": "Prompt", "handoff": "Agent"}
TYPES = {"string": str, "number": int, "boolean": bool, "strings": list}
# Present on every caller, so a rule can always tell who vouched for it.
BUILT_IN = ("issuer", "name")
_TARGET_FIELDS = {"name", "uri", "server"}
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}")
_RULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
_INT64 = 2 ** 63
MISSING = "Rules need the Cedar library. Install it with: pip install 'agentic-ledger[policy]'"


def _never(node):
    """True when what is left of a condition can no longer hold, whatever the target turns out to be.

    A part that is already false settles an "and" even when the part before it is still
    unknown: the rule then either does not match or cannot be evaluated, and a rule that
    cannot be evaluated is skipped.
    """
    if not isinstance(node, dict):
        return False
    if node == {"Value": False}:
        return True
    for joiner, settle in (("&&", any), ("||", all)):
        pair = node.get(joiner)
        if isinstance(pair, dict) and len(node) == 1:
            return settle(_never(pair.get(side)) for side in ("left", "right"))
    return False


def _ruled_out(left):
    """What is left of a rule once the caller alone has ruled it out."""
    return any((part.get("kind") == "when" and _never(part.get("body")))
               or (part.get("kind") == "unless" and part.get("body") == {"Value": True})
               for part in left.get("conditions") or [] if isinstance(part, dict))


class _Everywhere:
    def __contains__(self, server):
        return True


_Anywhere = _Everywhere()


def _servers(scope):
    """The servers a rule's target can be on, from the part before any condition. None means any."""
    ref = scope.get("entity") or (scope.get("in") or {}).get("entity")
    if not isinstance(ref, dict) or not isinstance(ref.get("id"), str):
        return None
    kind = str(ref.get("type", "")).rpartition("::")[2]
    if kind == "Server":
        return {ref["id"]}
    if kind in ("Tool", "Resource", "Prompt"):
        return {ref["id"].partition("/")[0]}
    return set() if kind == "Agent" else None


class PolicyError(ValueError):
    """The policy file cannot be used. Stops the ledger from starting."""


class Unsafe(ValueError):
    """Arguments that must never reach the rules."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str | None = None       # why not, as a tool-record reason code
    rules: tuple = ()               # names of the rules that decided it
    errors: tuple = ()              # names of rules that could not be evaluated


def _cedar():
    try:
        import cedarpy
    except ImportError:
        raise PolicyError(MISSING) from None
    return cedarpy


def names(raw, what):
    if (not isinstance(raw, list) or len(raw) > 128 or len(set(map(str, raw))) != len(raw)
            or not all(isinstance(v, str) and _NAME.fullmatch(v) for v in raw)):
        raise PolicyError(f"List up to 128 {what} with lowercase names.")
    return tuple(raw)


def attribute_types(raw):
    if (not isinstance(raw, dict) or len(raw) > 64 or set(raw) & set(BUILT_IN)
            or not all(isinstance(k, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", k) and v in TYPES
                       for k, v in raw.items())):
        raise PolicyError('Name each attribute in lowercase and give it a type: "string", "number", '
                          '"boolean" or "strings". The names "issuer" and "name" are taken.')
    return dict(raw)


def typed(types, raw):
    """A caller's attributes, checked against the declared types. Raises ValueError."""
    if not isinstance(raw, dict) or raw.keys() - types.keys():
        raise ValueError("Use only attributes the configuration declares.")
    for key, value in raw.items():
        kind = types[key]
        ok = (type(value) is TYPES[kind] if kind != "strings" else
              isinstance(value, list) and len(value) <= 64 and all(isinstance(v, str) for v in value))
        if kind == "number":
            ok = ok and -_INT64 <= value < _INT64
        if kind in ("string", "strings"):
            ok = ok and all(len(v) <= 256 and v.isprintable() for v in ([value] if kind == "string" else value))
        if not ok:
            raise ValueError(f"Attribute {key} must be a {kind} value.")
    return dict(raw)


def prepare(value):
    """The copy of a call's arguments that the rules see.

    Cedar is stricter than JSON. An empty value is left out, and a number
    Cedar cannot hold is shown as text. A name that starts with two
    underscores refuses the call: Cedar reads such names as instructions
    to build its own kinds of value, and a caller must only ever hand the
    rules plain data. The tool server always gets the arguments as sent.
    """
    if isinstance(value, dict):
        if any(key.startswith("__") for key in value):
            raise Unsafe
        return {key: prepare(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [prepare(item) for item in value if item is not None]
    if isinstance(value, float) or (type(value) is int and not -_INT64 <= value < _INT64):
        return repr(value)
    return value


def _uid(kind, ref):
    return {"type": f"{NAMESPACE}::{kind}", "id": ref}


def _quoted(kind, ref):
    return f'{NAMESPACE}::{kind}::"' + ref.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Policy:
    """A checked policy file, ready to decide."""

    def __init__(self, text, *, roles, attributes, servers, identities, issuers):
        self.text = text
        cedar = _cedar()
        self.roles, self.attributes = tuple(roles), dict(attributes)
        self.servers, self.identities, self.issuers = set(servers), set(identities), set(issuers)
        try:
            tree = json.loads(cedar.policies_to_json_str(text))
            self._set = cedar.PolicySet.from_str(text)
        except Exception as error:
            raise PolicyError(f"The policy file does not parse: {error}") from None
        if tree.get("templates") or tree.get("templateLinks"):
            raise PolicyError("Policy templates are not supported. Write each rule out in full.")
        if not tree.get("staticPolicies"):
            raise PolicyError("The policy file has no rules, so every call would be refused. "
                              "Add a rule or remove policy_file.")
        self._names, self._covers, self._shuts, self.rules = {}, {}, {}, []
        for key, rule in tree["staticPolicies"].items():
            name = (rule.get("annotations") or {}).get("id")
            if not isinstance(name, str) or not _RULE.fullmatch(name):
                raise PolicyError('Every rule needs a name: put @id("a-short-name") above it. '
                                  "The audit trail records these names.")
            if name in self._names.values():
                raise PolicyError(f'Two rules are named "{name}". Give each rule its own name.')
            self._names[key] = name
            self._check(name, rule)
            scope = rule.get("resource") or {}
            self._covers[key] = _servers(scope)
            if rule["effect"] == "forbid" and scope.get("op") == "in" and not rule.get("conditions"):
                # A forbid on a whole server with no condition refuses everything there.
                self._shuts[key] = next(iter(self._covers[key] or ()), None)
            self.rules.append({"id": name, "effect": rule["effect"]})
        # Every entity a request touches is listed. One that is missing would count as
        # unknown when the rules are asked what a caller might be shown.
        self._fixed = [{"uid": _uid(kind, ref), "attrs": {}, "parents": []}
                       for kind, refs in (("Role", self.roles), ("Action", ACTIONS.values())) for ref in refs]
        self._cedar = cedar

    # ── checks at startup ────────────────────────────────────────────────

    def _check(self, name, rule):
        def fail(message):
            raise PolicyError(f'Rule "{name}": {message}')

        def entity(ref):
            kind, _, short = str(ref.get("type", "")).rpartition("::")
            value = ref.get("id")
            if kind != NAMESPACE or not isinstance(value, str):
                fail(f"{ref.get('type')} is not something the ledger knows. Use Ledger::Agent, Role, Server, "
                     "Tool, Resource, Prompt or Action.")
            server = value.partition("/")[0]
            if short == "Role" and value not in self.roles:
                fail(f'the role "{value}" is not in the configuration\'s roles list.')
            elif short == "Server" and value not in self.servers:
                fail(f'the server "{value}" is not configured.')
            elif short in ("Tool", "Resource", "Prompt") and (server not in self.servers or "/" not in value):
                fail(f'"{value}" must be a configured server, a slash, then the name.')
            elif short == "Action" and value not in ACTIONS.values():
                fail(f'"{value}" is not an action. Use ' + ", ".join(ACTIONS.values()) + ".")
            elif short == "Agent" and value not in self.identities and value.partition(":")[0] not in self.issuers:
                fail(f'the agent "{value}" is not a configured identity. A caller from an identity service is '
                     'written as "issuer-name:subject".')
            elif short not in ("Role", "Server", "Tool", "Resource", "Prompt", "Action", "Agent"):
                fail(f"Ledger::{short} is not something the ledger knows.")

        def walk(node):
            if isinstance(node, list):
                for item in node:
                    walk(item)
                return
            if not isinstance(node, dict):
                return
            if isinstance(node.get("__entity"), dict):
                return entity(node["__entity"])
            if isinstance(node.get("entity_type"), str) and not node["entity_type"].startswith(NAMESPACE + "::"):
                fail(f"{node['entity_type']} is not something the ledger knows.")
            if "attr" in node and isinstance(node.get("left"), dict) and "Var" in node["left"]:
                variable, attr = node["left"]["Var"], node["attr"]
                if variable == "principal" and attr not in self.attributes and attr not in BUILT_IN:
                    fail(f'the caller has no attribute "{attr}". Declare it under [agents.attributes].')
                if variable == "resource" and attr not in _TARGET_FIELDS:
                    fail(f'a target has no "{attr}". It has name, uri and server.')
                if variable == "context" and attr != "arguments":
                    fail(f'the call has no "{attr}". A rule reads arguments as context.arguments.')
            for item in node.values():
                walk(item)

        for part in ("principal", "action", "resource"):
            scope = rule.get(part) or {}
            for ref in [scope["entity"]] if "entity" in scope else scope.get("entities", []):
                entity(ref)
            if isinstance(scope.get("entity_type"), str) and not scope["entity_type"].startswith(NAMESPACE + "::"):
                fail(f"{scope['entity_type']} is not something the ledger knows.")
        walk(rule.get("conditions", []))

    # ── deciding ─────────────────────────────────────────────────────────

    def _entities(self, caller, kind, server, item):
        attrs = {**caller.attributes, "issuer": caller.issuer, "name": caller.name}
        rows = [*self._fixed,
                {"uid": _uid("Agent", caller.entity), "attrs": attrs,
                 "parents": [_uid("Role", role) for role in caller.roles if role in self.roles]}]
        if item is None:
            return rows
        if kind == "handoff":
            if item != caller.entity:
                rows.append({"uid": _uid("Agent", item), "attrs": {}, "parents": []})
            return rows
        field = "uri" if kind == "resource" else "name"
        rows.append({"uid": _uid("Server", server), "attrs": {}, "parents": []})
        rows.append({"uid": _uid(TARGETS[kind], server + "/" + item), "attrs": {field: item, "server": server},
                     "parents": [_uid("Server", server)]})
        return rows

    def _request(self, caller, kind, server, item):
        request = {"principal": _quoted("Agent", caller.entity), "action": _quoted("Action", ACTIONS[kind])}
        if item is not None:
            request["resource"] = _quoted(TARGETS[kind], item if kind == "handoff" else server + "/" + item)
        return request

    def _named(self, keys):
        return tuple(sorted(self._names.get(key, key) for key in keys))

    def decide(self, caller, kind, server, item, arguments=None):
        """Allowed or refused, with the names of the rules that decided it."""
        try:
            context = {} if kind in ("handoff", "resource") else {"arguments": prepare(arguments or {})}
        except Unsafe:
            return Decision(False, "unsafe_arguments")
        request = dict(self._request(caller, kind, server, item), context=context)
        try:
            answer = self._cedar.is_authorized(request, self._set, self._entities(caller, kind, server, item))
        except Exception:
            return Decision(False, "policy_error")
        found = self._named(answer.diagnostics.reasons)
        if answer.diagnostics.errors:
            broken = [key for key in self._names if any(f"`{key}`" in str(e) for e in answer.diagnostics.errors)]
            return Decision(False, "policy_error", found, self._named(broken))
        if answer.decision == self._cedar.Decision.Allow:
            return Decision(True, None, found)
        return Decision(False, "forbidden" if found else "not_granted", found)

    def possible(self, caller, kind, server, item=None):
        """False only when the rules refuse this whatever the arguments are.

        With `item` left out the target is unknown too: false only when
        the caller can do nothing of this kind at all.
        """
        try:
            answer = self._cedar.is_authorized_partial(
                self._request(caller, kind, server, item), self._set, self._entities(caller, kind, server, item))
            if answer.decision == self._cedar.Decision.Deny:
                return False
            if item is not None or kind == "handoff" or answer.decision == self._cedar.Decision.Allow:
                return True
            # No target was named, so the rules could not weigh where each one applies. A permit
            # rule still open for this caller counts only when it names this server, or names none.
            live = {key: left for key, left in answer.residuals.items() if not _ruled_out(left)}
            if any(self._shuts.get(key) == server for key in live):
                return False
            return any(server in covers for covers in self._open(live))
        except Exception:
            return False

    def _open(self, live):
        """Where each permit rule that might still apply to the caller reaches."""
        for key, left in live.items():
            if left.get("effect") != "permit":
                continue
            covers = self._covers.get(key)
            yield _Anywhere if covers is None else covers


def exported(gateway):
    """Cedar rules that decide exactly as the configuration's lists do."""
    actions = (("tools", "tool"), ("resources", "resource"), ("prompts", "prompt"))
    out = ["// Written by `agenticledger agents export-policy` from the lists in the configuration.",
           "// Review it, point policy_file at it, then remove the lists.", ""]
    for name in sorted(gateway.tools):
        for family, kind in actions:
            grants = sorted(gateway.grants[family][name])
            if grants:
                out += _rule(name, family, kind, [_quoted(TARGETS[kind], grant) for grant in grants])
        peers = sorted(gateway.handoffs[name])
        if peers:
            out += _rule(name, "handoffs", "handoff", [_quoted("Agent", peer) for peer in peers])
    return "\n".join(out)


def _rule(name, family, kind, targets):
    listed = ",\n    ".join(targets)
    return [f'@id("{name}-{family}")', "permit (",
            f"  principal == {_quoted('Agent', name)},",
            f"  action == {_quoted('Action', ACTIONS[kind])},",
            "  resource", ") when {", f"  resource in [\n    {listed}\n  ]", "};", ""]
