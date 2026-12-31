"""Entitlements for the tool gateway: roles, attributes, Cedar rules and tokens from an identity service."""
import base64
import json
import re
import time

import httpx2 as httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

pytest.importorskip("cedarpy")

from agenticledger import cli  # noqa: E402
from agenticledger.proxy import agent_tokens  # noqa: E402
from agenticledger.proxy.agent_policy import (  # noqa: E402
    Policy,
    PolicyError,
    exported,
    prepare,
    typed,
)
from agenticledger.proxy.agent_tokens import Issuer, TokenError, parse_keys  # noqa: E402
from agenticledger.proxy.agents import AgentGateway, Caller  # noqa: E402

from . import test_agents  # noqa: E402
from .test_agents import ADMIN, bearer, rpc  # noqa: E402
from .test_tool_record import ledger  # noqa: E402


@pytest.fixture
def settings(monkeypatch):
    from cryptography.fernet import Fernet

    for name, value in (("API_KEY", "master-key"), ("HANDOFF_KEY", Fernet.generate_key().decode())):
        monkeypatch.setenv("AGENTICLEDGER_" + name, value)


RULES = '''
// Anyone with the drafter role may read and draft mail.
@id("drafters")
permit (
  principal in Ledger::Role::"mail-drafter",
  action == Ledger::Action::"call_tool",
  resource in Ledger::Server::"mail"
) when { ["read", "draft"].contains(resource.name) };

// The sender role may send, for production missions, to the owner's domain.
@id("sender")
permit (
  principal in Ledger::Role::"mail-sender",
  action == Ledger::Action::"call_tool",
  resource == Ledger::Tool::"mail/send"
) when {
  principal has environment && principal.environment == "prod" &&
  principal has run_id &&
  context.arguments.to like "*@example.org"
};

@id("senders-may-delete")
permit (
  principal in Ledger::Role::"mail-sender",
  action == Ledger::Action::"call_tool",
  resource == Ledger::Tool::"mail/delete"
);

// Nobody deletes mail, whatever else is permitted.
@id("no-delete")
forbid (
  principal,
  action == Ledger::Action::"call_tool",
  resource == Ledger::Tool::"mail/delete"
);

@id("lyra-reads-the-handbook")
permit (
  principal == Ledger::Agent::"lyra",
  action in [Ledger::Action::"read_resource", Ledger::Action::"get_prompt"],
  resource in Ledger::Server::"mail"
);

@id("workflow-hands-to-lyra")
permit (
  principal == Ledger::Agent::"team:workflow-7",
  action == Ledger::Action::"send_handoff",
  resource == Ledger::Agent::"lyra"
);
'''
KNOWN = dict(roles=("mail-drafter", "mail-sender"), attributes={"environment": "string", "run_id": "string"},
             servers={"mail"}, identities={"lyra", "mission-sender"}, issuers={"team"})
MAIL = "/agents/mcp/mail"
SENDER = {"environment": "prod", "run_id": "mission-41"}


def caller(name="lyra", roles=(), attributes=None, issuer="agenticledger"):
    entity = name if issuer == "agenticledger" else issuer + ":" + name
    return Caller("agent", "agent", None, name, issuer=issuer, roles=tuple(roles), attributes=attributes or {},
                  entity=entity)


def policy(text=RULES, **changed):
    return Policy(text, **{**KNOWN, **changed})


# ── the rules themselves ─────────────────────────────────────────────────────

def test_rules_decide_by_role_attribute_and_argument():
    rules = policy()
    drafter = caller(roles=["mail-drafter"])
    sender = caller("mission-sender", ["mail-sender"], SENDER)

    def ask(who, tool, **arguments):
        found = rules.decide(who, "tool", "mail", tool, arguments)
        return found.allowed, found.reason, found.rules

    assert ask(drafter, "draft", body="hi") == (True, None, ("drafters",))
    assert ask(drafter, "send", to="dana@example.org") == (False, "not_granted", ())
    assert ask(sender, "send", to="dana@example.org") == (True, None, ("sender",))
    # A condition on an argument narrows the same grant.
    assert ask(sender, "send", to="dana@elsewhere.org") == (False, "not_granted", ())
    # A condition on a verified attribute does too.
    assert ask(caller("mission-sender", ["mail-sender"], {"environment": "prod"}), "send",
               to="dana@example.org") == (False, "not_granted", ())
    assert ask(caller("mission-sender", ["mail-sender"], dict(SENDER, environment="test")), "send",
               to="dana@example.org") == (False, "not_granted", ())
    # Forbid wins over a rule that permits.
    assert ask(sender, "delete") == (False, "forbidden", ("no-delete",))
    # No role, no access.
    assert ask(caller("mission-sender", attributes=SENDER), "send", to="dana@example.org")[0] is False


def test_patterns_the_guide_recommends():
    sender = caller("mission-sender", ["mail-sender"], SENDER)
    outside = caller("workflow-7", ["mail-sender"], SENDER, issuer="team")
    # A role kept for credentials the ledger issues itself.
    kept = policy(RULES + '''@id("only-the-ledger-grants-sender")
        forbid (principal in Ledger::Role::"mail-sender", action, resource)
        unless { principal.issuer == "agenticledger" };''')
    assert kept.decide(sender, "tool", "mail", "send", {"to": "dana@example.org"}).allowed
    refused = kept.decide(outside, "tool", "mail", "send", {"to": "dana@example.org"})
    assert (refused.allowed, refused.reason, refused.rules) == (False, "forbidden", ("only-the-ledger-grants-sender",))
    assert policy().decide(outside, "tool", "mail", "send", {"to": "dana@example.org"}).allowed
    # Every recipient in a list must be one of a fixed set.
    fixed = policy('''@id("known-recipients")
        permit (principal in Ledger::Role::"mail-sender", action, resource == Ledger::Tool::"mail/send")
        when { ["dana@example.org", "sam@example.org"].containsAll(context.arguments.to) };''')
    assert fixed.decide(sender, "tool", "mail", "send", {"to": ["sam@example.org", "dana@example.org"]}).allowed
    assert not fixed.decide(sender, "tool", "mail", "send", {"to": ["sam@example.org", "eve@elsewhere.net"]}).allowed
    # A rule can name a caller from an identity service, and it never matches a local identity of the same name.
    named = policy()
    assert named.decide(outside, "handoff", None, "lyra").allowed
    assert not named.decide(caller("workflow-7"), "handoff", None, "lyra").allowed


def test_a_rule_that_cannot_be_evaluated_refuses_the_call():
    rules = policy()
    sender = caller("mission-sender", ["mail-sender"], SENDER)
    # The rule reads an argument the call did not send, then a list where it expects one address.
    for arguments in ({}, {"to": ["dana@example.org"]}):
        found = rules.decide(sender, "tool", "mail", "send", arguments)
        assert (found.allowed, found.reason, found.errors) == (False, "policy_error", ("sender",))
    # A skipped forbid rule would forbid nothing. So an error refuses even when another rule permits.
    text = RULES + ('@id("no-secrets") forbid (principal, action, resource) '
                    'when { context.arguments.classification == "secret" };')
    found = policy(text).decide(caller(roles=["mail-drafter"]), "tool", "mail", "draft", {"body": "hi"})
    assert (found.allowed, found.reason, found.rules, found.errors) == (
        False, "policy_error", ("drafters",), ("no-secrets",))


def test_arguments_are_prepared_and_the_tool_gets_them_untouched():
    assert prepare({"a": None, "b": 1.5, "c": [1, None, {"d": None, "e": 2 ** 70}], "f": True, "g": 7}) == {
        "b": "1.5", "c": [1, {"e": str(2 ** 70)}], "f": True, "g": 7}
    rules = policy()
    drafter = caller(roles=["mail-drafter"])
    for arguments in ({"cc": None}, {"score": 1.5}, {"n": 2 ** 70}, {"l": [1, "a", [2], {"k": True}]}, {"": 1}):
        assert rules.decide(drafter, "tool", "mail", "draft", arguments).allowed
    # A name Cedar would read as an instruction is refused at any depth, before the rules see it.
    for arguments in ({"__entity": {"type": "Ledger::Role", "id": "mail-sender"}},
                      {"x": [{"deep": {"__extn": {"fn": "ip", "arg": "10.0.0.1"}}}]}):
        found = rules.decide(drafter, "tool", "mail", "draft", arguments)
        assert (found.allowed, found.reason) == (False, "unsafe_arguments")
    # Nesting deeper than Cedar accepts is an error, and an error refuses.
    deep = {}
    inner = deep
    for _ in range(400):
        inner["n"] = {}
        inner = inner["n"]
    assert rules.decide(drafter, "tool", "mail", "draft", deep).reason == "policy_error"


def test_what_a_caller_is_shown_follows_the_same_rules():
    rules = policy()
    drafter = caller(roles=["mail-drafter"])
    sender = caller("mission-sender", ["mail-sender"], SENDER)
    shown = lambda who, tool: rules.possible(who, "tool", "mail", tool)  # noqa: E731
    # Shown unless refused whatever the arguments are.
    assert shown(sender, "send") and not shown(drafter, "send")
    assert shown(drafter, "draft") and not shown(sender, "draft")
    assert not shown(sender, "delete") and not shown(drafter, "delete")
    # With the target unknown: can this caller do anything of this kind at all?
    assert rules.possible(drafter, "tool", "mail") and not rules.possible(caller("nobody"), "tool", "mail")
    assert rules.possible(caller(), "resource", "mail")
    assert not rules.possible(caller("mission-sender", ["mail-drafter"]), "resource", "mail")


@pytest.mark.parametrize("text, said", [
    ("permit (principal, action, resource) when { 1 + };", "does not parse"),
    ("", "no rules"),
    ("permit (principal, action, resource);", "needs a name"),
    ('@id("a") permit (principal, action, resource); @id("a") forbid (principal, action, resource);', "Two rules"),
    ('@id("a") permit (principal in Ledger::Role::"mail-reader", action, resource);', "mail-reader"),
    ('@id("a") permit (principal, action, resource in Ledger::Server::"post");', '"post" is not configured'),
    ('@id("a") permit (principal, action, resource == Ledger::Tool::"post/send");', "post/send"),
    ('@id("a") permit (principal, action, resource == Ledger::Tool::"send");', "slash"),
    ('@id("a") permit (principal, action == Ledger::Action::"call", resource);', "not an action"),
    ('@id("a") permit (principal == Ledger::Agent::"ghost", action, resource);', "ghost"),
    ('@id("a") permit (principal == Ledger::Agent::"other:x", action, resource);', "other:x"),
    ('@id("a") permit (principal == Other::User::"x", action, resource);', "Other::User"),
    ('@id("a") permit (principal, action, resource) when { principal.enviroment == "prod" };', "enviroment"),
    ('@id("a") permit (principal, action, resource) when { principal has clearance };', "clearance"),
    ('@id("a") permit (principal, action, resource) when { resource.owner == "x" };', "owner"),
    ('@id("a") permit (principal, action, resource) when { context.run_id == "x" };', "run_id"),
    ('@id("a") permit (principal, action, resource) when { principal in Ledger::Role::"typo" };', "typo"),
    ('@id("a") permit (principal == ?principal, action, resource);', "templates"),
])
def test_a_policy_file_with_a_mistake_stops_startup(text, said):
    with pytest.raises(PolicyError) as stopped:
        policy(text)
    assert said in str(stopped.value)


def test_attributes_are_typed():
    types = {"environment": "string", "level": "number", "verified": "boolean", "teams": "strings"}
    good = {"environment": "prod", "level": 3, "verified": True, "teams": ["a", "b"]}
    assert typed(types, good) == good
    for bad in ({"other": "x"}, {"environment": 1}, {"level": "3"}, {"level": True}, {"level": 2 ** 63},
                {"verified": 1}, {"teams": "a"}, {"teams": [1]}, {"environment": "x" * 257}, {"environment": "a\nb"}):
        with pytest.raises(ValueError):
            typed(types, bad)


# ── one source of policy ────────────────────────────────────────────────────

LISTS = {
    "servers": {"mail": {"url": "https://mail.invalid/mcp"}},
    "identities": {
        "lyra": {"tools": ["mail/read", "mail/draft"], "resources": ["mail/file:///handbook"],
                 "prompts": ["mail/greet"], "handoffs": ["mission-sender"]},
        "mission-sender": {"tools": ["mail/send"], "inbox": {"mode": "queue"}},
    },
}
ENTITLED = {
    "servers": {"mail": {"url": "https://mail.invalid/mcp"}},
    "identities": {"lyra": {"inbox": {"mode": "queue"}}, "mission-sender": {}},
    "roles": ["mail-drafter", "mail-sender"],
    "attributes": {"environment": "string", "run_id": "string"},
}


@pytest.fixture
def rules_file(tmp_path):
    path = tmp_path / "agents.cedar"
    path.write_text(RULES.replace('principal == Ledger::Agent::"team:workflow-7"', 'principal in Ledger::Role::"mail-sender"'))
    return str(path)


def test_lists_and_a_policy_file_are_never_both_in_force(settings, rules_file, tmp_path):
    AgentGateway(dict(ENTITLED, policy_file=rules_file), True, True)
    # Lists left beside an enforcing policy file stop startup, and the message says what to remove.
    with pytest.raises(ValueError) as stopped:
        AgentGateway(dict(ENTITLED, policy_file=rules_file,
                          identities={"lyra": {"tools": ["mail/read"]}, "mission-sender": {}}), True, True)
    assert "remove tools from agent lyra" in str(stopped.value) and "log_only" in str(stopped.value)
    empty = tmp_path / "empty.cedar"
    empty.write_text("// nothing yet\n")
    # Each setting is refused for its own reason, and the message says which.
    for bad, why in (
            (dict(ENTITLED, policy_mode="enforce"), "needs a policy_file"),
            (dict(ENTITLED, policy_file=rules_file, policy_mode="audit"), 'is "enforce" or "log_only"'),
            (dict(ENTITLED, policy_file="agents.cedar"), "must be a full path"),
            (dict(ENTITLED, policy_file=str(tmp_path / "missing.cedar")), "Cannot read the policy file"),
            (dict(ENTITLED, policy_file=str(empty)), "has no rules"),
            (dict(ENTITLED, policy_file=rules_file, roles=["mail-drafter"]),
             'the role "mail-sender" is not in the configuration'),
            (dict(ENTITLED, roles=["Mail Drafter"]), "roles with lowercase names"),
            (dict(ENTITLED, attributes={"issuer": "string"}), 'The names "issuer" and "name" are taken'),
            (dict(ENTITLED, attributes={"level": "float"}), "give it a type"),
            (dict(ENTITLED, issuers={"team": {"issuer": "https://id.example.org", "audience": "ledger",
                                              "keys_url": "https://id.example.org/keys"}}), "Set policy_file")):
        with pytest.raises(ValueError, match=re.escape(why)):
            AgentGateway(bad, True, True)


def test_exported_rules_decide_exactly_as_the_lists_do(settings, tmp_path):
    lists = AgentGateway(LISTS, True, True)
    text = exported(lists)
    rules = Policy(text, roles=(), attributes={}, servers={"mail"}, identities=set(LISTS["identities"]), issuers=())
    targets = {"tool": ["read", "draft", "send", "delete"], "resource": ["file:///handbook", "file:///other"],
               "prompt": ["greet", "other"]}
    for name in LISTS["identities"]:
        for kind, items in targets.items():
            for item in items:
                assert rules.decide(caller(name), kind, "mail", item).allowed == lists.permits(
                    name, kind, "mail/" + item), (name, kind, item)
        for peer in LISTS["identities"]:
            assert rules.decide(caller(name), "handoff", None, peer).allowed == lists.permits(name, "handoff", peer)
    # The command writes the same text, and the checker accepts a file made from it.
    config = tmp_path / "ledger.toml"
    config.write_text('[agents.servers.mail]\nurl = "https://mail.invalid/mcp"\n'
                      '[agents.identities.lyra]\ntools = ["mail/read"]\n')
    assert cli.main(["agents", "check-policy", "--config", str(config)]) == 0


def test_export_and_check_commands(settings, tmp_path, capsys, rules_file):
    config = tmp_path / "ledger.toml"
    config.write_text('[agents.servers.mail]\nurl = "https://mail.invalid/mcp"\n'
                      '[agents.identities.lyra]\ntools = ["mail/read", "mail/draft"]\n')
    assert cli.main(["agents", "export-policy", "--config", str(config)]) == 0
    text = capsys.readouterr().out
    assert '@id("lyra-tools")' in text and 'Ledger::Tool::"mail/draft"' in text
    # Moving over: point at the exported file, remove the lists, and the check passes.
    exported_file = tmp_path / "exported.cedar"
    exported_file.write_text(text)
    config.write_text(f'[agents]\npolicy_file = "{exported_file}"\n[agents.servers.mail]\n'
                      'url = "https://mail.invalid/mcp"\n[agents.identities.lyra]\n')
    assert cli.main(["agents", "check-policy", "--config", str(config)]) == 0
    assert "Rules: 1. Mode: enforce." in capsys.readouterr().out
    exported_file.write_text(text.replace("lyra-tools", "lyra tools"))
    assert cli.main(["agents", "check-policy", "--config", str(config)]) == 1
    assert "needs a name" in capsys.readouterr().err


def test_the_policy_check_runs_where_the_secrets_are_not_kept(settings, tmp_path, capsys, rules_file, monkeypatch):
    monkeypatch.delenv("AGENTICLEDGER_AGENT_SECRET_MAIL", raising=False)
    config = tmp_path / "ledger.toml"
    config.write_text(f'[agents]\npolicy_file = "{rules_file}"\nroles = ["mail-drafter", "mail-sender"]\n'
                      '[agents.attributes]\nenvironment = "string"\nrun_id = "string"\n'
                      '[agents.servers.mail]\nurl = "https://mail.invalid/mcp"\n'
                      'key_env = "AGENTICLEDGER_AGENT_SECRET_MAIL"\n'
                      '[agents.identities.lyra]\n[agents.identities.mission-sender]\n')
    # Startup needs the secret, and says which one.
    with pytest.raises(ValueError, match="AGENTICLEDGER_AGENT_SECRET_MAIL is not set"):
        AgentGateway(json.loads(config_values(config)), True, True)
    # The check reads the rules without it, and says what it could not check.
    assert cli.main(["agents", "check-policy", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "Valid. Rules:" in out
    assert "Not checked: AGENTICLEDGER_AGENT_SECRET_MAIL is not set on this machine." in out
    monkeypatch.setenv("AGENTICLEDGER_AGENT_SECRET_MAIL", "a-real-secret")
    assert cli.main(["agents", "check-policy", "--config", str(config)]) == 0
    assert "Not checked" not in capsys.readouterr().out


# ── the gateway with rules in force ─────────────────────────────────────────

def issue(client, name, roles=(), attributes=None, expect=201):
    reply = client.post(f"/api/agents/{name}/credentials", headers=ADMIN,
                        json={"hours": 1, "roles": list(roles), "attributes": attributes or {}})
    assert reply.status_code == expect, reply.text
    return reply.json()


def mail(client, card, tool, **arguments):
    return client.post(MAIL, headers={**bearer(card), "x-agenticledger-session-id": "mission-41"},
                       json=rpc(name=tool, arguments=arguments))


def mail_server(request):
    data = json.loads(request.content) if request.content else {}
    method = data.get("method")
    if request.method == "DELETE" or method == "notifications/initialized":
        return httpx.Response(202)
    if method == "initialize":
        result = {"protocolVersion": test_agents.VERSION, "capabilities": {}}
    elif method == "tools/list":
        result = {"tools": [{"name": name, "inputSchema": {"type": "object"}} for name in ("read", "draft", "send", "delete")]}
    else:
        result = {"content": [{"type": "text", "text": "done"}]}
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "result": result})


def entitled(proxy, rules_file, **changed):
    c, sent = ledger(proxy, config={**ENTITLED, "policy_file": rules_file, **changed})
    recorded = []

    def record(request):
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            recorded.append(json.loads(request.content)["params"])
        return mail_server(request)

    c.app.state.agents.transport = httpx.MockTransport(record)
    return c, recorded


def test_the_scenario_with_roles_and_conditions(proxy, settings, rules_file):
    c, sent = entitled(proxy, rules_file)
    drafter = issue(c, "lyra", ["mail-drafter"])
    sender = issue(c, "mission-sender", ["mail-sender"], SENDER)
    assert (sender["roles"], sender["attributes"]) == (["mail-sender"], SENDER)
    assert "done" in mail(c, drafter, "draft", body="hello").text
    # The drafter may not send. The caller is not told which rule refused it.
    refused = mail(c, drafter, "send", to="dana@example.org").json()
    assert refused["error"] == {"code": -32003, "message": "Access denied."}
    assert "done" in mail(c, sender, "send", to="dana@example.org", body="hello").text
    assert mail(c, sender, "send", to="dana@elsewhere.org").json()["error"]["code"] == -32003
    # The same identity with a credential for a test mission, and one with no mission at all.
    assert "error" in mail(c, issue(c, "mission-sender", ["mail-sender"], dict(SENDER, environment="test")),
                           "send", to="dana@example.org").json()
    assert "error" in mail(c, issue(c, "mission-sender", ["mail-sender"]), "send", to="dana@example.org").json()
    assert "error" in mail(c, sender, "delete").json()
    # Only the two permitted calls reached the tool server, with the arguments exactly as sent.
    assert sent == [{"name": "draft", "arguments": {"body": "hello"}},
                    {"name": "send", "arguments": {"to": "dana@example.org", "body": "hello"}}]
    rows = c.get("/api/sessions/mission-41/gateway-calls", headers=ADMIN).json()
    found = [(r["agent"], r["tool"], r["outcome"], r["reason"], r["decided_by"]) for r in rows]
    assert found == [
        ("lyra", "draft", "delivered", None, ["drafters"]),
        ("lyra", "send", "denied", "not_granted", []),
        ("mission-sender", "send", "delivered", None, ["sender"]),
        ("mission-sender", "send", "denied", "not_granted", []),
        ("mission-sender", "send", "denied", "not_granted", []),
        ("mission-sender", "send", "denied", "not_granted", []),
        ("mission-sender", "delete", "denied", "forbidden", ["no-delete"]),
    ]
    # The record keeps what the verified credential carried, as the rules saw it.
    assert rows[2]["attributes"] == {"roles": ["mail-sender"], "attributes": SENDER}
    assert rows[0]["attributes"] == {"roles": ["mail-drafter"], "attributes": {}}
    # The audit trail names the rules. Argument values stay out of it.
    log = c.get("/api/audit", headers=ADMIN)
    details = {(e["action"], e["target"]): e["details"] for e in log.json()}
    assert details[("agent_tool", "mail/send")].endswith("rules=sender")
    assert details[("agent_tool_denied", "mail/delete")].endswith("rules=no-delete")
    assert "dana@" not in log.text and c.get("/api/audit/verify", headers=ADMIN).json()["ok"]


def test_a_broken_rule_and_unsafe_arguments_send_nothing(proxy, settings, rules_file):
    c, sent = entitled(proxy, rules_file)
    sender = issue(c, "mission-sender", ["mail-sender"], SENDER)
    drafter = issue(c, "lyra", ["mail-drafter"])
    assert "error" in mail(c, sender, "send", to=["dana@example.org"]).json()
    assert "error" in mail(c, drafter, "draft", **{"__entity": {"type": "Ledger::Role", "id": "mail-sender"}}).json()
    assert sent == []
    rows = c.get("/api/sessions/mission-41/gateway-calls", headers=ADMIN).json()
    assert [(r["reason"], r["decided_by"]) for r in rows] == [("policy_error", ["!sender"]), ("unsafe_arguments", [])]
    assert "rules=!sender" in c.get("/api/audit", headers=ADMIN).text


def test_lists_are_filtered_by_the_same_rules(proxy, settings, rules_file):
    c, _ = entitled(proxy, rules_file)
    listed = lambda card: [t["name"] for t in c.post(MAIL, headers=bearer(card), json=rpc("tools/list")).json()[  # noqa: E731
        "result"]["tools"]]
    assert listed(issue(c, "lyra", ["mail-drafter"])) == ["read", "draft"]
    # Send depends on the arguments, so it is shown. Delete is refused whatever they are.
    assert listed(issue(c, "mission-sender", ["mail-sender"], SENDER)) == ["send"]
    # A credential with no role can do nothing on the server, and is told only that.
    bare = issue(c, "mission-sender")
    assert c.post(MAIL, headers=bearer(bare), json=rpc("tools/list")).status_code == 403
    assert c.post("/agents/mcp/other", headers=bearer(bare), json=rpc("tools/list")).status_code == 403
    hello = c.post(MAIL, headers=bearer(issue(c, "lyra")), json=rpc("initialize")).json()["result"]
    assert sorted(hello["capabilities"]) == ["prompts", "resources"]      # lyra-reads-the-handbook, by name


def test_credentials_carry_only_what_the_configuration_declares(proxy, settings, rules_file):
    c, _ = entitled(proxy, rules_file)
    for roles, attributes in ((["admin"], {}), (["mail-sender", "mail-sender"], {}), ("mail-sender", {}),
                              ([], {"clearance": "high"}), ([], {"environment": 5}), ([], {"issuer": "x"})):
        reply = c.post("/api/agents/lyra/credentials", headers=ADMIN,
                       json={"hours": 1, "roles": roles, "attributes": attributes})
        assert reply.status_code == 400, (roles, attributes)
    card = issue(c, "mission-sender", ["mail-sender"], SENDER)
    me = c.get("/agents/me", headers=bearer(card)).json()
    assert (me["id"], me["issuer"], me["roles"], me["attributes"], me["policy_mode"]) == (
        "mission-sender", "agenticledger", ["mail-sender"], SENDER, "enforce")
    registry = c.get("/api/agents", headers=ADMIN).json()
    assert registry["credentials"][0] == {"agent": "mission-sender", "person": None, "person_id": None, "program": None, "token_id": card["token_id"],
                                           "expires_at": card["expires_at"], "roles": ["mail-sender"],
                                           "attributes": SENDER}
    assert registry["policy"]["mode"] == "enforce" and registry["policy"]["roles"] == ["mail-drafter", "mail-sender"]
    assert {"id": "no-delete", "effect": "forbid"} in registry["policy"]["rules"]
    # Rule text and the file's location are not part of the page.
    assert "example.org" not in json.dumps(registry) and rules_file not in json.dumps(registry)
    assert "roles=mail-sender" in c.get("/api/audit", headers=ADMIN).text


def test_a_role_the_configuration_drops_stops_counting(proxy, settings, rules_file):
    c, sent = entitled(proxy, rules_file)
    card = issue(c, "mission-sender", ["mail-sender"], SENDER)
    assert "done" in mail(c, card, "send", to="dana@example.org").text
    # The credential still says mail-sender. The configuration no longer declares that role or that attribute.
    c.app.state.agents.roles = ("mail-drafter",)
    c.app.state.agents.attributes = {"environment": "string"}
    me = c.get("/agents/me", headers=bearer(card)).json()
    assert (me["roles"], me["attributes"]) == ([], {"environment": "prod"})
    assert mail(c, card, "send", to="dana@example.org").status_code == 403 and len(sent) == 1


def test_permission_check_names_the_rules_and_sends_nothing(proxy, settings, rules_file):
    c, sent = entitled(proxy, rules_file)
    check = lambda **body: c.post("/api/agents/check", headers=ADMIN, json=body)  # noqa: E731
    allowed = check(agent="mission-sender", kind="tool", target="mail/send", roles=["mail-sender"],
                    attributes=SENDER, arguments={"to": "dana@example.org"}).json()
    assert (allowed["allowed"], allowed["rules"], allowed["mode"]) == (True, ["sender"], "enforce")
    refused = check(agent="mission-sender", kind="tool", target="mail/delete", roles=["mail-sender"]).json()
    assert (refused["allowed"], refused["reason"], refused["rules"]) == (False, "forbidden", ["no-delete"])
    broken = check(agent="mission-sender", kind="tool", target="mail/send", roles=["mail-sender"],
                   attributes=SENDER).json()
    assert (broken["allowed"], broken["reason"], broken["errors"]) == (False, "policy_error", ["sender"])
    assert check(agent="lyra", kind="resource", target="mail/file:///handbook").json()["allowed"]
    assert not check(agent="lyra", kind="tool", target="other/send").json()["allowed"]
    assert check(agent="mission-sender", kind="handoff", target="lyra", roles=["mail-sender"]).json()["allowed"]
    # The older address still answers, for the same question.
    assert c.post("/api/agents/lyra/preview", headers=ADMIN,
                  json={"kind": "tool", "target": "mail/draft", "roles": ["mail-drafter"]}).json()["allowed"]
    for bad in (dict(agent="ghost", kind="tool", target="mail/send"),
                dict(agent="lyra", kind="call", target="mail/send"),
                dict(agent="lyra", kind="tool", target="mail/send", roles=["admin"]),
                dict(agent="lyra", kind="tool", target="mail/send", arguments=[1]),
                dict(agent="lyra", kind="tool", target="mail/send", issuer="other"),
                dict(agent="lyra", kind="tool", target="mail/send", extra=1)):
        assert check(**bad).status_code == 400, bad
    assert c.post("/api/agents/check", json={}).status_code in (401, 403)
    assert sent == [] and c.get("/api/sessions/mission-41/gateway-calls", headers=ADMIN).status_code == 404


def test_handoffs_are_decided_by_the_rules_too(proxy, settings, rules_file):
    c, _ = entitled(proxy, rules_file)
    sender = issue(c, "mission-sender", ["mail-sender"])
    drafter = issue(c, "lyra", ["mail-drafter"])
    send = lambda card, to: c.post(f"/agents/handoff/{to}", headers={**bearer(card), "idempotency-key": "m-1"},  # noqa: E731
                                   json={"message": "over to you"})
    assert send(issue(c, "mission-sender"), "lyra").status_code == 403
    assert send(sender, "mission-sender").status_code == 403           # the rule names lyra, and it has no inbox
    assert send(sender, "lyra").status_code == 202
    assert c.post("/agents/inbox/claim", headers=bearer(sender)).status_code == 403
    delivery = c.post("/agents/inbox/claim", headers=bearer(drafter)).json()["delivery"]
    assert (delivery["from"], delivery["message"]) == ("mission-sender", "over to you")
    assert "agent_enqueue" in c.get("/api/audit", headers=ADMIN).text


# ── trying rules before they bite ───────────────────────────────────────────

def test_log_only_lets_the_lists_decide_and_reports_each_difference(proxy, settings, rules_file):
    c, sent = entitled(proxy, rules_file, identities=LISTS["identities"], policy_mode="log_only")
    lyra = issue(c, "lyra", ["mail-drafter"])
    sender = issue(c, "mission-sender", ["mail-sender"], SENDER)
    assert "done" in mail(c, lyra, "draft", body="x").text                     # both agree: allowed
    assert "error" in mail(c, lyra, "send", to="dana@example.org").json()      # both agree: refused
    assert "done" in mail(c, sender, "send", to="dana@elsewhere.org").text     # the list allows, the rules would not
    assert "error" in mail(c, sender, "delete").json()                         # both agree: refused
    assert "done" in mail(c, issue(c, "lyra"), "read").text                    # no role: the rules would refuse
    assert [call["name"] for call in sent] == ["draft", "send", "read"]
    rows = c.get("/api/sessions/mission-41/gateway-calls", headers=ADMIN).json()
    assert all(row["decided_by"] == ["grants"] for row in rows)
    differences = [e for e in c.get("/api/audit", headers=ADMIN).json() if e["action"] == "agent_policy_differs"]
    assert sorted((e["actor"], e["target"]) for e in differences) == [("lyra", "mail/read"), ("mission-sender", "mail/send")]
    assert all("lists=allow rules_would=refuse reason=not_granted" in e["details"] for e in differences)
    registry = c.get("/api/agents", headers=ADMIN).json()
    assert (registry["policy"]["mode"], registry["policy"]["differences"]) == ("log_only", 2)
    answer = c.post("/api/agents/check", headers=ADMIN, json={
        "agent": "mission-sender", "kind": "tool", "target": "mail/send", "roles": ["mail-sender"],
        "attributes": SENDER, "arguments": {"to": "dana@elsewhere.org"}}).json()
    assert answer["allowed"] and answer["rules"] == ["grants"]
    assert answer["rules_would"] == {"allowed": False, "reason": "not_granted", "rules": [], "errors": []}


def config_values(path):
    from agenticledger.config import _file_values
    return _file_values(path)["AGENTICLEDGER_AGENTS"]


# ── tokens from an identity service ─────────────────────────────────────────

def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _int(number, size=None):
    return _b64(number.to_bytes(size or (number.bit_length() + 7) // 8, "big"))


class Service:
    """A stand-in identity service with one key of each accepted kind."""

    issuer, audience = "https://identity.example.org", "https://ledger.example.org/agents"

    def __init__(self):
        self.rsa = rsa.generate_private_key(65537, 2048)
        self.ec = ec.generate_private_key(ec.SECP256R1())
        self.ed = ed25519.Ed25519PrivateKey.generate()

    def jwks(self):
        r, e = self.rsa.public_key().public_numbers(), self.ec.public_key().public_numbers()
        return {"keys": [
            {"kty": "RSA", "kid": "rsa-1", "use": "sig", "alg": "RS256", "n": _int(r.n), "e": _int(r.e)},
            {"kty": "EC", "kid": "ec-1", "crv": "P-256", "x": _int(e.x, 32), "y": _int(e.y, 32)},
            {"kty": "OKP", "kid": "ed-1", "crv": "Ed25519", "x": _b64(self.ed.public_key().public_bytes_raw())},
            {"kty": "RSA", "kid": "enc-1", "use": "enc", "n": _int(r.n), "e": _int(r.e)},
        ]}

    def token(self, method="ES256", kid=None, header=None, **claims):
        claims = {"iss": self.issuer, "aud": self.audience, "sub": "workflow-7", "exp": time.time() + 300, **claims}
        head = {"alg": method, "typ": "JWT", "kid": kid or {"RS256": "rsa-1", "ES256": "ec-1", "EdDSA": "ed-1"}.get(
            method, "rsa-1"), **(header or {})}
        signed = _b64(json.dumps(head).encode()) + "." + _b64(json.dumps(
            {k: v for k, v in claims.items() if v is not None}).encode())
        if method == "RS256":
            signature = self.rsa.sign(signed.encode(), padding.PKCS1v15(), hashes.SHA256())
        elif method == "ES256":
            r, s = decode_dss_signature(self.ec.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
            signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        elif method == "EdDSA":
            signature = self.ed.sign(signed.encode())
        else:
            signature = b"unsigned"
        return signed + "." + _b64(signature)


@pytest.fixture(scope="module")
def service():
    return Service()


@pytest.fixture
def trusted(proxy, settings, tmp_path, service):
    """A ledger that trusts the service through a local key file, with the rules in force."""
    keys = tmp_path / "team-keys.json"
    keys.write_text(json.dumps(service.jwks()))
    rules = tmp_path / "agents.cedar"
    rules.write_text(RULES)
    c, sent = entitled(proxy, str(rules), issuers={"team": {
        "issuer": service.issuer, "audience": service.audience, "keys_file": str(keys)}})
    return c, sent, keys


def with_token(token):
    return {"authorization": "Bearer " + token, "x-agenticledger-session-id": "mission-41"}


def send(client, token, to="dana@example.org"):
    return client.post(MAIL, headers=with_token(token), json=rpc(name="send", arguments={"to": to}))


@pytest.mark.parametrize("method", ["RS256", "ES256", "EdDSA"])
def test_a_token_from_a_trusted_service_is_a_caller(trusted, service, method):
    c, sent, _ = trusted
    token = service.token(method, roles=["mail-sender", "not-declared"], environment="prod", run_id="mission-41",
                          jti="tok-123", email="someone@example.org")
    assert "done" in send(c, token).text and sent == [{"name": "send", "arguments": {"to": "dana@example.org"}}]
    me = c.get("/agents/me", headers={"authorization": "Bearer " + token}).json()
    # Only declared roles and declared attributes are read. Other claims are ignored.
    # The caller is named as the rules name it, so it is never taken for a local identity.
    assert me == {"id": "team:workflow-7", "issuer": "team", "roles": ["mail-sender"],
                  "attributes": SENDER, "policy_mode": "enforce"}
    (row,) = c.get("/api/sessions/mission-41/gateway-calls", headers=ADMIN).json()
    assert (row["agent"], row["issuer"], row["token_id"], row["decided_by"]) == (
        "team:workflow-7", "team", "tok-123", ["sender"])
    assert row["attributes"] == {"roles": ["mail-sender"], "attributes": SENDER}
    entry = next(e for e in c.get("/api/audit", headers=ADMIN).json() if e["action"] == "agent_tool")
    assert entry["actor"] == "team:workflow-7" and entry["details"] == "issuer=team jti=tok-123 rules=sender"
    # The caller's token is never passed on to the tool server.
    assert token not in json.dumps(c.get("/api/audit", headers=ADMIN).json())


def test_tokens_that_must_be_refused(trusted, service):
    c, sent, _ = trusted
    good = dict(roles=["mail-sender"], environment="prod", run_id="mission-41")
    other = Service()
    head, body, signature = service.token(**good).split(".")
    forged = _b64(json.dumps({"alg": "ES256", "kid": "ec-1"}).encode()) + "." + _b64(json.dumps(
        {"iss": service.issuer, "aud": service.audience, "sub": "admin", "exp": time.time() + 300,
         "roles": ["mail-sender"], "environment": "prod", "run_id": "x"}).encode()) + "." + signature
    refused = {
        "made for a different gateway": service.token(aud="https://other-gateway.example.org", **good),
        "made for a list of other gateways": service.token(aud=["https://a.example.org", "https://b.example.org"], **good),
        "expired": service.token(exp=time.time() - 120, **good),
        "no expiry": service.token(exp=None, **good),
        "not valid yet": service.token(nbf=time.time() + 600, **good),
        "another issuer": service.token(iss="https://evil.example.org", **good),
        "signed by another service": other.token(**good),
        "no signature": service.token("none", **good),
        "shared-secret signing": service.token("HS256", **good),
        "method does not match the key": service.token("ES256", kid="rsa-1", **good),
        "unknown key": service.token(kid="ec-9", **good),
        "an encryption key": service.token("RS256", kid="enc-1", **good),
        "claims changed after signing": forged,
        "an unknown demand": service.token(header={"crit": ["exp2"]}, **good),
        "no subject": service.token(sub=None, **good),
        "roles in the wrong shape": service.token(roles="mail-sender", environment="prod", run_id="mission-41"),
        "an attribute of the wrong type": service.token(roles=["mail-sender"], environment=7, run_id="mission-41"),
        "too long": service.token(padding="x" * 20000, **good),
    }
    for why, token in refused.items():
        reply = send(c, token)
        # Whatever the reason, the caller is told the same thing. A bearer too long to be a
        # token at all is treated as no credential.
        assert (reply.status_code, reply.json()["detail"]) == (
            (401, "An agent bearer credential is required.") if why == "too long"
            else (403, "Invalid, disabled or expired agent.")), why
    assert sent == []
    assert c.get("/api/sessions/mission-41/gateway-calls", headers=ADMIN).status_code == 404
    rejected = [e for e in c.get("/api/audit", headers=ADMIN).json() if e["action"] == "agent_rejected"]
    # Every token that was read and refused is in the audit trail, with no name taken from it.
    assert len(rejected) == len(refused) - 1 and all(e["actor"] is None for e in rejected)
    # A good token still works afterwards, and a list of audiences that includes this gateway is accepted.
    assert "done" in send(c, service.token(aud=["https://a.example.org", service.audience], **good)).text


def test_a_vouched_caller_is_never_taken_for_a_local_identity(trusted, service):
    c, _, _ = trusted
    lyra = issue(c, "lyra", ["mail-drafter"])
    # The service names a subject "lyra". The rule for the local identity lyra does not apply to it.
    token = service.token(sub="lyra", roles=[])
    headers = {"authorization": "Bearer " + token}
    assert c.post(MAIL, headers=headers, json=rpc("resources/list")).status_code == 403
    assert c.post(MAIL, headers=bearer(lyra), json=rpc("initialize")).status_code == 200
    # Nor can it read lyra's inbox.
    assert c.post("/agents/inbox/claim", headers=headers).status_code == 403
    assert c.post("/agents/inbox/" + "0" * 64 + "/ack", headers=headers, json={"lease": "x"}).status_code == 403
    assert c.get("/agents/me", headers=headers).json()["issuer"] == "team"
    # A rule written for it names the issuer, and its handoff arrives under that full name.
    headers["idempotency-key"] = "m-2"
    assert c.post("/agents/handoff/lyra", headers=headers, json={"message": "hi"}).status_code == 403
    workflow = {"authorization": "Bearer " + service.token(), "idempotency-key": "m-3"}
    assert c.post("/agents/handoff/lyra", headers=workflow, json={"message": "hi"}).status_code == 202
    assert c.post("/agents/inbox/claim", headers=bearer(lyra)).json()["delivery"]["from"] == "team:workflow-7"


def test_keys_from_a_file_can_be_replaced_without_a_restart(trusted, service):
    c, _, keys = trusted
    good = dict(roles=["mail-sender"], environment="prod", run_id="mission-41")
    newcomer = Service()
    assert send(c, newcomer.token(**good)).status_code == 403
    time.sleep(0.01)
    keys.write_text(json.dumps(newcomer.jwks()))
    assert "done" in send(c, newcomer.token(**good)).text
    # The old keys are gone with the old file.
    assert send(c, service.token(**good)).status_code == 403
    # A broken replacement never widens trust and never locks the door: the last good keys stay.
    time.sleep(0.01)
    keys.write_text("{not json")
    assert "done" in send(c, newcomer.token(**good)).text


def test_keys_from_an_address_are_fetched_cached_and_refreshed(service, monkeypatch):
    fetched = []
    current = {"keys": service.jwks()}

    def keys_server(request):
        fetched.append(str(request.url))
        return httpx.Response(200, json=current["keys"])

    transport = httpx.MockTransport(keys_server)
    issuer = Issuer("team", {"issuer": service.issuer, "audience": service.audience,
                             "keys_url": "https://identity.example.org/keys", "roles_claim": "realm_access.roles"})

    async def check(token, now):
        header, claims = agent_tokens.unverified(token)
        return await issuer.verify(token, header, claims, transport, now)

    import asyncio
    run = asyncio.new_event_loop().run_until_complete
    now = time.time()
    token = service.token(realm_access={"roles": ["mail-sender"]})
    assert run(check(token, now)) == ("workflow-7", ["mail-sender"])
    assert run(check(token, now + 5)) == ("workflow-7", ["mail-sender"]) and len(fetched) == 1
    # An unknown key ID asks the service again, at most once a minute.
    newcomer = Service()
    for _ in range(3):
        with pytest.raises(TokenError):
            run(check(newcomer.token(kid="ec-2"), now + 61))
    assert len(fetched) == 2
    # After a key change the new keys are picked up on the next allowed fetch.
    current["keys"] = newcomer.jwks()
    # A key replaced under the same ID is picked up when the cached keys are ten minutes old.
    with pytest.raises(TokenError):
        run(check(newcomer.token(), now + 130))
    assert run(check(newcomer.token(exp=now + 9000), now + 700))[0] == "workflow-7" and len(fetched) == 3
    with pytest.raises(TokenError):
        run(check(service.token(exp=now + 9000), now + 701))
    # When the service cannot be reached, known keys keep working for an hour and then stop.
    current["keys"] = None
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    assert run(check(newcomer.token(exp=now + 9000), now + 700 + 1800))[0] == "workflow-7"
    with pytest.raises(TokenError):
        run(check(newcomer.token(exp=now + 9000), now + 700 + 3700))


def test_issuer_settings_are_checked(tmp_path, service):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps(service.jwks()))
    base = {"issuer": service.issuer, "audience": service.audience}
    assert set(parse_keys(service.jwks())) == {"rsa-1", "ec-1", "ed-1"}
    assert Issuer("team", dict(base, keys_file=str(keys))).summary() == {
        "id": "team", "issuer": service.issuer, "audience": service.audience, "keys": "file", "roles_claim": "roles"}
    Issuer("team", dict(base, keys_url="http://127.0.0.1:9400/jwks"))       # a test service on this machine
    weak = tmp_path / "weak.json"
    small = rsa.generate_private_key(65537, 1024).public_key().public_numbers()
    weak.write_text(json.dumps({"keys": [{"kty": "RSA", "kid": "w", "n": _int(small.n), "e": _int(small.e)}]}))
    for bad, why in (
            (base, "exactly one of keys_url and keys_file"),
            (dict(base, keys_file=str(keys), keys_url="https://id.example.org/keys"), "exactly one of"),
            (dict(base, keys_url="http://identity.example.org/keys"), "keys_url must be an https address"),
            (dict(base, keys_url="https://user:pw@identity.example.org/keys"), "no sign-in details"),
            (dict(base, keys_file="keys.json"), "keys_file must be a full path"),
            (dict(base, keys_file=str(tmp_path / "missing.json")), "cannot read keys from"),
            (dict(base, keys_file=str(weak)), "weak.json holds no"),
            (dict(base, keys_file=str(keys), extra=1), "use issuer, audience, one of"),
            (dict(audience="x", keys_file=str(keys)), "issuer must be a short piece of text"),
            (dict(base, keys_file=str(keys), roles_claim=""), "roles_claim must be a short piece of text")):
        with pytest.raises(ValueError, match=re.escape(why)):
            Issuer("team", bad)
    with pytest.raises(ValueError):
        agent_tokens.issuers({"a": dict(base, keys_file=str(keys)), "b": dict(base, keys_file=str(keys))})


def test_a_kept_session_follows_the_caller_not_one_token(proxy, settings, tmp_path, service):
    """An identity service hands out short tokens. A fresh token from the same caller keeps the session.
    Every call in it is still decided by the rules, with what that call's own token carries."""
    keys, rules = tmp_path / "team-keys.json", tmp_path / "agents.cedar"
    keys.write_text(json.dumps(service.jwks()))
    rules.write_text(RULES)
    c, sent = entitled(proxy, str(rules), servers={"mail": {"url": "https://mail.invalid/mcp", "sessions": True}},
                       issuers={"team": {"issuer": service.issuer, "audience": service.audience,
                                         "keys_file": str(keys)}})
    first = service.token(roles=["mail-sender"], environment="prod", run_id="mission-41", jti="tok-1")
    hello = c.post(MAIL, headers=with_token(first), json=rpc("initialize"))
    held = {"mcp-session-id": hello.headers["mcp-session-id"]}

    def send_in(token, to="dana@example.org"):
        return c.post(MAIL, headers={**with_token(token), **held}, json=rpc(name="send", arguments={"to": to}))

    assert "done" in send_in(first).text
    fresh = service.token(roles=["mail-sender"], environment="prod", run_id="mission-41", jti="tok-2")
    assert "done" in send_in(fresh).text
    # Inside the session the rules still decide: outside the domain, and without the role.
    assert send_in(fresh, to="eve@elsewhere.net").json()["error"]["message"] == "Access denied."
    assert send_in(service.token(roles=["mail-drafter"], jti="tok-3")).json()["error"]["message"] == "Access denied."
    # Another caller from the same service finds nothing behind the ID.
    other = service.token(sub="workflow-8", roles=["mail-sender"], environment="prod", run_id="mission-41")
    assert send_in(other).status_code == 404
    assert len(sent) == 2
    (row,) = c.get("/api/agents", headers=ADMIN).json()["sessions"]
    assert (row["agent"], row["issuer"], row["calls"]) == ("team:workflow-7", "team", 2)
    records = c.get("/api/sessions/mission-41/gateway-calls", headers=ADMIN).json()
    assert [r["tool_session"] for r in records if r["outcome"] == "delivered"] == [row["ref"]] * 2


# ── found in review before release ───────────────────────────────────────────

def test_a_caller_reaches_only_the_servers_its_rules_name():
    two = dict(servers={"mail", "vault"})
    rules = policy(**two)
    drafter, nobody = caller("mission-sender", ["mail-drafter"]), caller("mission-sender")
    # Every rule in RULES names the mail server, so nothing lets anyone in at the vault.
    assert rules.possible(drafter, "tool", "mail") and not rules.possible(drafter, "tool", "vault")
    assert rules.possible(caller(), "resource", "mail") and not rules.possible(caller(), "resource", "vault")
    assert not rules.possible(nobody, "tool", "mail") and not rules.possible(nobody, "tool", "vault")
    head = '@id("extra") permit (principal == Ledger::Agent::"lyra", action == Ledger::Action::"call_tool", '
    for target, reaches in (
            ('resource in Ledger::Server::"vault"', True),
            ('resource == Ledger::Tool::"vault/open"', True),
            ('resource is Ledger::Tool in Ledger::Server::"vault"', True),
            # A rule that names no server may apply on any of them.
            ("resource", True),
            ("resource is Ledger::Tool", True),
            ('resource == Ledger::Tool::"mail/open"', False)):
        wider = policy(RULES + head + target + ");", **two)
        assert wider.possible(caller(), "tool", "vault") is reaches, target
        # A rule for someone else changes nothing for this caller.
        assert not wider.possible(drafter, "tool", "vault"), target
    # A forbid on the whole server shuts the door whatever else is permitted.
    shut = policy(RULES + head + 'resource);\n@id("no-vault") forbid (principal, action, resource in '
                  'Ledger::Server::"vault");', **two)
    assert not shut.possible(caller(), "tool", "vault") and shut.possible(caller(), "tool", "mail")
    # What the caller alone settles is settled at the door, wherever the rule writes it.
    staging, prod = (caller("mission-sender", ["mail-drafter"], {"environment": env}) for env in ("staging", "prod"))
    by_tool, by_caller = '["read"].contains(resource.name)', 'principal has environment && principal.environment == "prod"'
    for condition in (by_tool + " && " + by_caller, by_caller + " && " + by_tool):
        narrow = policy('@id("prod-reads") permit (principal in Ledger::Role::"mail-drafter", action == '
                        'Ledger::Action::"call_tool", resource in Ledger::Server::"mail") when { ' + condition + " };")
        assert narrow.possible(prod, "tool", "mail") and not narrow.possible(staging, "tool", "mail"), condition
        assert narrow.possible(prod, "tool", "mail", "read") and not narrow.possible(prod, "tool", "mail", "send")
    either = policy('@id("either") permit (principal in Ledger::Role::"mail-drafter", action, resource in '
                    'Ledger::Server::"mail") when { ' + by_caller + ' || resource.name == "read" };')
    assert either.possible(staging, "tool", "mail") and either.possible(staging, "tool", "mail", "read")
    assert not either.possible(staging, "tool", "mail", "send")
    # A forbid for one caller shuts it for that caller only.
    anyone = '@id("extra") permit (principal, action == Ledger::Action::"call_tool", resource);\n'
    one = policy(RULES + anyone + '@id("not-the-sender") forbid (principal == Ledger::Agent::"mission-sender", '
                 'action, resource in Ledger::Server::"vault");', **two)
    assert one.possible(caller(), "tool", "vault") and not one.possible(nobody, "tool", "vault")
    assert one.possible(nobody, "tool", "mail")
    # A forbid with a condition may not apply, so it does not shut the server.
    maybe = policy(RULES + anyone + '@id("no-secrets") forbid (principal, action, resource in '
                   'Ledger::Server::"vault") when { resource.name == "secrets" };', **two)
    assert maybe.possible(caller(), "tool", "vault")
    assert maybe.possible(caller(), "tool", "vault", "open") and not maybe.possible(caller(), "tool", "vault", "secrets")


def test_a_caller_with_rules_for_one_server_is_turned_away_at_another(proxy, settings, rules_file):
    servers = {"mail": {"url": "https://mail.invalid/mcp"},
               "vault": {"url": "https://vault.invalid/mcp", "sessions": True}}
    c, sent = entitled(proxy, rules_file, servers=servers)
    contacted = []
    c.app.state.agents.transport = httpx.MockTransport(lambda r: contacted.append(r) or mail_server(r))
    card = issue(c, "lyra", ["mail-drafter"])
    vault = "/agents/mcp/vault"
    for body in (rpc("initialize"), rpc("tools/list"), rpc(name="open", arguments={})):
        assert c.post(vault, headers=bearer(card), json=body).status_code == 403
    # No session was opened, and the tool server never heard of it.
    assert c.get("/api/agents", headers=ADMIN).json()["sessions"] == [] and contacted == []
    assert '"agent_server_denied"' in c.get("/api/audit", headers=ADMIN).text
    assert mail(c, card, "draft", body="hi").json()["result"]["content"][0]["text"] == "done"


def test_a_tool_whose_name_the_record_cannot_carry_is_never_shown_or_delivered(proxy, settings, tmp_path):
    rules = tmp_path / "wide.cedar"
    rules.write_text('@id("lyra-uses-mail") permit (principal == Ledger::Agent::"lyra", '
                     'action == Ledger::Action::"call_tool", resource in Ledger::Server::"mail");')
    c, sent = entitled(proxy, str(rules))
    calls = []

    def server(request):
        data = json.loads(request.content) if request.content else {}
        if data.get("method") == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "result": {"tools": [
                {"name": name, "inputSchema": {"type": "object"}} for name in ("read", "send mail", "ns/send")]}})
        if data.get("method") == "tools/call":
            calls.append(data["params"]["name"])
        return mail_server(request)

    c.app.state.agents.transport = httpx.MockTransport(server)
    card = issue(c, "lyra")
    listed = c.post(MAIL, headers=bearer(card), json=rpc("tools/list")).json()["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["read"]
    for name in ("send mail", "ns/send"):
        assert mail(c, card, name).json()["error"]["message"] == "Access denied."
    assert mail(c, card, "read").json()["result"]["content"][0]["text"] == "done"
    assert calls == ["read"]
    rows = c.get("/api/sessions/mission-41/gateway-calls", headers=ADMIN).json()
    # Every delivered call is on the record under its name. The two refused ones went nowhere.
    assert [(row["tool"], row["outcome"], row["reason"]) for row in rows] == [
        (None, "denied", "not_granted"), (None, "denied", "not_granted"), ("read", "delivered", None)]


def test_a_malformed_bearer_is_refused_and_never_crashes(trusted):
    c, _, _ = trusted
    deep = _b64(b"[" * 11000)
    assert agent_tokens.unverified(deep + ".e30.x") is None and agent_tokens.unverified("e30." + deep + ".x") is None
    for bearer_text in (deep + ".e30.x", "e30." + deep + ".x", "..", "a.b.c", _b64(b"[]") + "." + _b64(b"7") + ".x"):
        reply = c.post(MAIL, headers={"authorization": "Bearer " + bearer_text}, json=rpc("tools/list"))
        assert reply.status_code in (401, 403), (bearer_text[:20], reply.status_code)


def test_a_token_that_names_no_key_gets_no_longer_life_from_stale_keys(service):
    only = {"keys": [key for key in service.jwks()["keys"] if key["kid"] == "ec-1"]}
    answers = {"status": 200}
    transport = httpx.MockTransport(lambda request: httpx.Response(answers["status"], json=only))
    issuer = Issuer("team", {"issuer": service.issuer, "audience": service.audience,
                             "keys_url": "https://identity.example.org/keys"})
    import asyncio
    run = asyncio.new_event_loop().run_until_complete
    now = time.time()

    async def check(token, at):
        header, claims = agent_tokens.unverified(token)
        return await issuer.verify(token, header, claims, transport, at)

    unnamed = service.token(header={"kid": None}, exp=now + 9000)
    named = service.token(exp=now + 9000)
    # The issuer has one key, so a token that names none is checked against it.
    assert run(check(unnamed, now))[0] == "workflow-7"
    answers["status"] = 503
    assert run(check(unnamed, now + 3590))[0] == "workflow-7"
    # Past the hour both are refused, in the same moment, whether or not a fetch was just tried.
    for token in (named, unnamed):
        with pytest.raises(TokenError):
            run(check(token, now + 3610))


def test_the_permission_check_refuses_a_malformed_question(proxy, settings, rules_file):
    c, _ = entitled(proxy, rules_file)
    good = {"agent": "lyra", "kind": "tool", "target": "mail/draft"}
    assert c.post("/api/agents/check", headers=ADMIN, json=good).status_code == 200
    for wrong in ({"kind": []}, {"kind": {}}, {"issuer": []}, {"issuer": {"a": 1}}, {"target": 7}, {"agent": None}):
        reply = c.post("/api/agents/check", headers=ADMIN, json={**good, **wrong})
        assert reply.status_code == 400, wrong


def _checker(service, keys, **raw):
    answers = {"reply": lambda request: httpx.Response(200, json=keys)}
    transport = httpx.MockTransport(lambda request: answers["reply"](request))
    issuer = Issuer("team", {"issuer": service.issuer, "audience": service.audience,
                             "keys_url": "https://identity.example.org/keys", **raw})
    import asyncio
    run = asyncio.new_event_loop().run_until_complete

    async def check(token, at):
        header, claims = agent_tokens.unverified(token)
        return await issuer.verify(token, header, claims, transport, at)

    return (lambda token, at: run(check(token, at))), answers


def test_thirty_seconds_of_clock_difference_are_forgiven_and_no_more(service):
    check, _ = _checker(service, service.jwks())
    now = time.time()
    assert check(service.token(exp=now - 10), now)[0] == "workflow-7"
    assert check(service.token(nbf=now + 10), now)[0] == "workflow-7"
    for late in (service.token(exp=now - 31), service.token(nbf=now + 31), service.token(exp=None),
                 service.token(exp="tomorrow"), service.token(nbf="soon")):
        with pytest.raises(TokenError):
            check(late, now)


@pytest.mark.parametrize("reply", [
    lambda request: httpx.Response(200, content=b"{not json"),
    lambda request: httpx.Response(200, content=b'{"keys": [], "pad": "' + b"x" * (300 * 1024) + b'"}'),
    lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example.org/keys"}),
    lambda request: httpx.Response(200, json={"keys": "none"}),
    lambda request: httpx.Response(500),
])
def test_a_key_address_that_answers_badly_gives_no_keys(service, reply):
    check, answers = _checker(service, service.jwks())
    answers["reply"] = reply
    with pytest.raises(TokenError, match="signing key is not among"):
        check(service.token(), time.time())


def test_signatures_and_methods_that_are_never_accepted(service):
    check, _ = _checker(service, service.jwks())
    now = time.time()
    good = service.token()
    head, body, signature = good.split(".")
    assert check(good, now)[0] == "workflow-7"
    # An ES256 signature is exactly 64 bytes. Anything else does not verify.
    for cut in (signature[:-4], signature + "AAAA", ""):
        with pytest.raises(TokenError, match="signature does not verify"):
            check(".".join([head, body, cut]), now)
    for method in ("none", "HS256", "RS512", "PS256"):
        with pytest.raises(TokenError, match="is not accepted"):
            check(service.token(method), now)
    # A method the ledger accepts, presented with a key of another kind.
    with pytest.raises(TokenError, match="does not match the key"):
        check(service.token("ES256", kid="rsa-1"), now)


def test_a_key_address_on_this_machine_may_be_plain_http(service):
    base = {"issuer": service.issuer, "audience": service.audience}
    for address in ("http://localhost:8180/keys", "http://127.0.0.1:8180/keys", "http://[::1]:8180/keys",
                    "https://identity.example.org/keys"):
        Issuer("team", {**base, "keys_url": address})
    for address in ("http://identity.example.org/keys", "http://10.0.0.5/keys", "ftp://localhost/keys",
                    "https://user:secret@identity.example.org/keys", "http://localhost.example.org/keys"):
        with pytest.raises(ValueError, match="keys_url"):
            Issuer("team", {**base, "keys_url": address})


def test_a_policy_file_needs_the_library_and_a_sensible_size(settings, rules_file, tmp_path, monkeypatch):
    big = tmp_path / "big.cedar"
    big.write_text(RULES + "// padding\n" * 120000)
    with pytest.raises(ValueError, match="larger than 1 MB"):
        AgentGateway(dict(ENTITLED, policy_file=str(big)), True, True)
    with pytest.raises(ValueError, match="full path"):
        AgentGateway(dict(ENTITLED, policy_file="agents.cedar"), True, True)
    with pytest.raises(ValueError, match="Cannot read the policy file"):
        AgentGateway(dict(ENTITLED, policy_file=str(tmp_path / "missing.cedar")), True, True)
    # Without the library the ledger does not start with rules it cannot evaluate.
    import sys
    monkeypatch.setitem(sys.modules, "cedarpy", None)
    with pytest.raises(ValueError, match=r"pip install 'agentic-ledger\[policy\]'"):
        AgentGateway(dict(ENTITLED, policy_file=rules_file), True, True)


def test_log_only_reports_a_call_the_lists_refuse_and_the_rules_would_allow(proxy, settings, rules_file):
    c, sent = entitled(proxy, rules_file, identities=LISTS["identities"], policy_mode="log_only")
    # The lists give the sender no right to draft. The drafter role, by the rules, would.
    card = issue(c, "mission-sender", ["mail-drafter"])
    assert mail(c, card, "draft", body="x").json()["error"]["message"] == "Access denied." and not sent
    (difference,) = [e for e in c.get("/api/audit", headers=ADMIN).json() if e["action"] == "agent_policy_differs"]
    assert (difference["actor"], difference["target"]) == ("mission-sender", "mail/draft")
    assert "lists=refuse rules_would=allow" in difference["details"] and "rules=drafters" in difference["details"]


def test_stored_roles_that_cannot_be_read_grant_nothing(proxy, settings, rules_file):
    c, sent = entitled(proxy, rules_file)
    card = issue(c, "lyra", ["mail-drafter"])
    assert "done" in mail(c, card, "draft", body="x").text
    store = c.app.state.store
    real = store.get_token_by_hash
    for damaged in ("{not json", "[]", '{"roles": "mail-drafter"}', '{"roles": ["mail-drafter"], "attributes": []}',
                    '{"attributes": {"environment": 7}}'):
        async def spoiled(digest, damaged=damaged):
            row = await real(digest)
            return row and dict(row, entitlements=damaged)

        store.get_token_by_hash = spoiled
        me = c.get("/agents/me", headers=bearer(card))
        assert me.status_code == 200 and (me.json()["roles"], me.json()["attributes"]) == ([], {}), damaged
        assert mail(c, card, "draft", body="x").status_code in (200, 403), damaged
        assert "done" not in mail(c, card, "draft", body="x").text, damaged
