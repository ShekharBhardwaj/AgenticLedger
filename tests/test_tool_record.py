"""The tool gateway keeps a readable record of each call, in every place the ledger shows a session."""
import hashlib
import json
import time
import uuid

import httpx2 as httpx
import pytest

from agenticledger.proxy import otel, tool_record
from agenticledger.proxy.agent_transport import VERSION
from agenticledger.proxy.export import build_export
from agenticledger.proxy.redact import build_redactor
from agenticledger.proxy.steps import build_steps

from . import test_agents, test_scope
from .conftest import openai_response
from .test_agents import ADMIN, LOCAL, MCP, bearer, grant, rpc

settings = test_agents.settings  # the gateway's keys
world = test_scope.world         # a ledger with work filed under two projects

CONFIG = {
    "servers": {"shop": {"url": "https://shop.invalid/mcp"}, "mail": {"url": "https://mail.invalid/mcp"}},
    "identities": {
        "support": {"tools": ["shop/lookup"], "resources": ["shop/file:///orders/7332"], "prompts": ["shop/greet"]},
        "sender": {"tools": ["mail/send"]},
    },
}
MISSION = {"x-agenticledger-session-id": "mission-1", "x-agenticledger-run-id": "run-1",
           "x-agenticledger-user-id": "dana"}
RECORDS = "/api/sessions/mission-1/gateway-calls"


def tool_server(answer=None):
    """A tool server that answers a call with `answer`, or raises it."""
    def reply(request):
        if request.method == "DELETE":
            return httpx.Response(204)
        data = json.loads(request.content)
        method = data["method"]
        if method == "initialize":
            result = {"protocolVersion": VERSION, "capabilities": {}}
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "lookup", "inputSchema": {"type": "object"}}]}
        elif isinstance(answer, Exception):
            raise answer
        elif method == "resources/read":
            result = {"contents": [{"uri": data["params"]["uri"], "text": "order 7332, two chairs"}]}
        elif method == "prompts/get":
            result = {"messages": [{"role": "user", "content": {"type": "text", "text": "Greet the customer"}}]}
        else:
            result = answer or {"content": [{"type": "text", "text": "order 7332"}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "result": result})
    return reply


def ledger(proxy, answer=None, config=CONFIG, **options):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), agent_config=config, **options)
    sent = []

    def record(request):
        if request.method == "POST":
            sent.append(request)
        return tool_server(answer)(request)

    client.app.state.agents.transport = httpx.MockTransport(record)
    return client, sent


def call(client, name="lookup", agent="support", path=MCP, labels=MISSION, **arguments):
    return client.post(path, headers={**bearer(grant(client, agent)), **labels},
                       json=rpc(name=name, arguments=arguments))


def records(client, path=RECORDS):
    reply = client.get(path, headers=ADMIN)
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    return reply.json()


def test_a_delivered_call_records_who_what_and_the_answer(proxy, settings):
    c, _ = ledger(proxy)
    card = grant(c)
    listed = c.post(MCP, headers={**bearer(card), **MISSION}, json=rpc("tools/list"))
    # A tool list is not a tool call, so the session has no record yet.
    assert listed.status_code == 200 and c.get(RECORDS, headers=ADMIN).status_code == 404
    reply = c.post(MCP, headers={**bearer(card), **MISSION}, json=rpc(name="lookup", arguments={"order": "7332"}))
    assert "order 7332" in reply.text
    (row,) = records(c)
    assert (row["agent"], row["server"], row["tool"], row["kind"]) == ("support", "shop", "lookup", "tool")
    assert (row["session_id"], row["run_id"], row["user_id"]) == ("mission-1", "run-1", "dana")
    assert row["token_id"] == card["token_id"] and row["issuer"] == "agenticledger"
    assert row["outcome"] == "delivered" and row["reason"] is None and row["decided_by"] == ["grants"]
    assert row["arguments"] == {"order": "7332"}
    assert row["result"] == {"content": [{"type": "text", "text": "order 7332"}]}
    assert row["truncated"] is False and row["latency_ms"] >= 0
    # The credential and the server's key are never part of the record.
    assert card["token"] not in json.dumps(row)
    assert "view_gateway_calls" in c.get("/api/audit", headers=ADMIN).text


def test_resource_reads_and_prompts_are_recorded_too(proxy, settings):
    c, _ = ledger(proxy)
    h = {**bearer(grant(c)), **MISSION}
    assert c.post(MCP, headers=h, json=rpc("resources/read", uri="file:///orders/7332")).status_code == 200
    assert c.post(MCP, headers=h, json=rpc("prompts/get", name="greet", arguments={"tone": "warm"})).status_code == 200
    read, prompt = records(c)
    # A resource address can carry private path segments. It is content, never the tool column.
    assert (read["kind"], read["tool"], read["arguments"]) == ("resource", None, {"uri": "file:///orders/7332"})
    assert "two chairs" in json.dumps(read["result"])
    assert (prompt["kind"], prompt["tool"], prompt["arguments"]) == ("prompt", "greet", {"tone": "warm"})
    assert "Greet the customer" in json.dumps(prompt["result"])


def test_refusals_are_recorded_with_what_was_attempted(proxy, settings):
    c, sent = ledger(proxy)
    refused = call(c, "refund", order="7332")
    assert refused.json()["error"]["code"] == -32003
    assert call(c, "send", path="/agents/mcp/mail", to="a@example.com").status_code == 403
    assert sent == []
    grants, server = records(c)
    assert (grants["outcome"], grants["reason"], grants["tool"]) == ("denied", "not_granted", "refund")
    assert grants["arguments"] == {"order": "7332"} and grants["result"] is None
    assert (server["outcome"], server["reason"], server["server"]) == ("denied", "no_server_access", "mail")
    # Both were decided by the configuration's lists, and the record says so.
    assert grants["decided_by"] == ["grants"] and server["decided_by"] == ["grants"]
    assert server["arguments"] == {"to": "a@example.com"}


def test_stop_all_and_a_stopped_run_refuse_and_record(proxy, settings):
    c, sent = ledger(proxy)
    assert c.post("/v1/chat/completions", headers=MISSION,
                  json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}).status_code == 200
    assert c.post("/api/runs/run-1/stop", headers=ADMIN).status_code == 200
    stopped = call(c, order="7332")
    assert stopped.status_code == 403 and "run is stopped" in stopped.text
    # The whole run is closed at the gateway, lists included. Another run is untouched.
    assert c.post(MCP, headers={**bearer(grant(c)), **MISSION}, json=rpc("tools/list")).status_code == 403
    assert sent == []
    assert call(c, labels={**MISSION, "x-agenticledger-run-id": "run-2"}, order="1").status_code == 200
    assert c.delete("/api/runs/run-1/stop", headers=ADMIN).status_code == 200
    assert call(c, order="7332").status_code == 200
    assert c.post("/api/stop", headers=ADMIN).is_success
    assert call(c, order="7332").status_code == 403
    rows = [(r["outcome"], r["reason"]) for r in records(c)]
    assert rows == [("stopped", "run_stopped"), ("delivered", None), ("delivered", None), ("stopped", "operator_stop")]
    assert c.get("/api/audit", headers=ADMIN).text.count("agent_stopped") == 3


@pytest.mark.parametrize("answer, outcome, status", [
    (httpx.ConnectError("refused"), "failed", 502),
    ({"content": [{"type": "text", "text": "no such order"}], "isError": True}, "tool_error", 200),
])
def test_failures_and_tool_errors_are_told_apart(proxy, settings, answer, outcome, status):
    c, _ = ledger(proxy, answer)
    assert call(c, order="9").status_code == status
    (row,) = records(c)
    assert row["outcome"] == outcome
    assert row["reason"] == ("no_confirmed_result" if outcome == "failed" else None)
    assert (row["result"] is None) is (outcome == "failed")


def test_a_local_name_pointing_outside_is_recorded_as_nothing_sent(proxy, settings):
    c, sent = ledger(proxy, config=LOCAL)

    async def lookup(host, port):
        return ["93.184.216.34"]

    c.app.state.agents.resolve = lookup
    assert call(c, order="9").status_code == 502
    (row,) = records(c)
    assert sent == [] and (row["outcome"], row["reason"]) == ("failed", "destination_not_local")


def test_metadata_only_capture_keeps_no_content(proxy, settings):
    c, _ = ledger(proxy, capture_level="metadata")
    h = {**bearer(grant(c)), **MISSION}
    assert call(c, order="7332").status_code == 200
    assert c.post(MCP, headers=h, json=rpc("resources/read", uri="file:///orders/7332")).status_code == 200
    tool, read = records(c)
    assert tool["arguments"] is None and tool["result"] is None and tool["tool"] == "lookup"
    assert tool["outcome"] == "delivered"
    assert read["arguments"] is None and read["result"] is None and read["tool"] is None
    # The value as it was sent and answered. Bare digits can turn up in an ID made at random.
    kept = json.dumps([tool, read])
    assert not any(content in kept for content in ("order 7332", "orders/7332", '"7332"'))


def test_redaction_runs_before_anything_is_stored(proxy, settings):
    answer = {"content": [{"type": "text", "text": "sent to dana@example.com"}]}
    c, sent = ledger(proxy, answer, redactor=build_redactor("email"))
    reply = call(c, to="dana@example.com")
    # The tool server and the agent see the real values. Only the stored copy changes.
    assert "dana@example.com" in reply.text and b"dana@example.com" in sent[-1].content
    (row,) = records(c)
    assert "dana@example.com" not in json.dumps(row) and "[REDACTED:email]" in json.dumps(row)


def test_long_values_are_cut_and_binary_parts_are_left_out(proxy, settings):
    answer = {"content": [{"type": "text", "text": "x" * 100_000},
                          {"type": "image", "mimeType": "image/png", "data": "A" * 4000}]}
    c, _ = ledger(proxy, answer)
    assert len(call(c, order="7332").content) > 100_000  # the agent gets all of it
    (row,) = records(c)
    assert row["truncated"] is True and row["arguments"] == {"order": "7332"}
    assert set(row["result"]) == {"cut_short", "full_size_bytes"}
    assert len(row["result"]["cut_short"].encode()) == tool_record.LIMIT
    small = {"content": [{"type": "image", "mimeType": "image/png", "data": "A" * 4000},
                         {"type": "resource", "resource": {"uri": "file:///a.pdf", "blob": "B" * 400}}]}
    kept, cut = tool_record.stored(small, "full", None)
    assert cut is False and kept["content"][0] == {
        "type": "image", "mimeType": "image/png", "data": "[binary, 3000 bytes, not stored]"}
    assert kept["content"][1]["resource"]["blob"] == "[binary, 300 bytes, not stored]"


def test_labels_are_bounded_and_never_decide_access(proxy, settings):
    c, sent = ledger(proxy)
    for bad in ("s" * 257, "line\x07bell"):
        reply = call(c, labels={"x-agenticledger-session-id": bad}, order="1")
        assert reply.status_code == 400 and "x-agenticledger-session-id" in reply.text
    assert sent == []
    # A label cannot name the agent. The record says who the credential says.
    assert call(c, labels={**MISSION, "x-agenticledger-agent-name": "sender"}, order="1").status_code == 200
    assert records(c)[0]["agent"] == "support"
    # No labels at all is allowed. The call is recorded without a session.
    assert call(c, labels={}, order="2").status_code == 200
    found = c.get("/api/gateway-calls?q=lookup", headers=ADMIN).json()
    assert sorted(r["session_id"] or "" for r in found) == ["", "mission-1"]


def test_a_call_that_cannot_be_recorded_is_not_sent(proxy, settings, monkeypatch):
    c, sent = ledger(proxy)

    async def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(c.app.state.store, "save_gateway_call", broken)
    reply = call(c, order="7332")
    assert reply.status_code == 503 and "Nothing was sent" in reply.text and sent == []
    assert c.get("/readyz").json()["gateway_record_failures"] == 1
    assert "agenticledger_gateway_record_failures_total 1" in c.get("/metrics", headers=ADMIN).text


def test_a_record_that_cannot_be_closed_never_changes_the_answer(proxy, settings, monkeypatch):
    c, _ = ledger(proxy)

    async def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(c.app.state.store, "finish_gateway_call", broken)
    assert "order 7332" in call(c, order="7332").text
    (row,) = records(c)
    assert row["outcome"] == "sent" and c.app.state.gateway_record_failures == 1
    # The timeline says so plainly once the longest time limit has passed.
    row["timestamp"] = time.time() - 3600
    (step,) = build_steps([], [], [], [row])["steps"]
    assert step["status"] == "unknown" and "never recorded" in step["detail"]["reason"]


def model_tool(name, arguments, at, tid="toolu_1"):
    return {"tool_call_id": tid, "tool_name": name, "arguments": json.dumps(arguments),
            "issued_by_action_id": None, "resolved_by_action_id": None, "session_id": "mission-1",
            "latency_ms": 40, "is_error": 0, "timestamp": at}


def gateway_row(tool="send", arguments=None, at=1000.0, outcome="delivered", **extra):
    return {"id": str(uuid.uuid4()), "timestamp": at, "latency_ms": 30, "agent": "sender", "server": "mail",
            "tool": tool, "kind": "tool", "session_id": "mission-1", "run_id": None, "outcome": outcome,
            "reason": None, "arguments": arguments, "result": {"content": [{"type": "text", "text": "queued"}]},
            "decided_by": ["grants"], "truncated": False, **extra}


def test_timeline_shows_one_step_for_one_event():
    args = {"to": "a@example.com", "body": "hello"}
    steps = build_steps([], [], [model_tool("mcp__mail__send", args, 999.9)], [gateway_row(arguments=dict(reversed(args.items())))])
    (step,) = steps["steps"]
    # The model-side step stays, with the gateway's side of the story folded in.
    assert step["source"] == "proxy" and step["name"] == "mcp__mail__send"
    assert step["detail"]["gateway"]["agent"] == "sender" and step["detail"]["gateway"]["outcome"] == "delivered"
    assert "queued" in step["output"] and "_args" not in step


def test_timeline_keeps_apart_what_it_cannot_match():
    args = {"to": "a@example.com"}
    model = [model_tool("mcp__mail__send", args, 999.0, "toolu_1"), model_tool("mcp__mail__send", args, 1005.0, "toolu_2")]
    rows = [gateway_row(arguments=args, at=1005.1, outcome="denied", reason="not_granted"),
            gateway_row(arguments={"to": "b@example.com"}, at=1001.0),          # other arguments
            gateway_row("resend", arguments=args, at=1002.0),                    # other tool
            gateway_row(arguments=None, at=1003.0),                              # content was not captured
            gateway_row(arguments=args, at=1004.0, truncated=True)]              # the stored copy is partial
    steps = build_steps([], [], model, rows)["steps"]
    assert len(steps) == 6 and steps == sorted(steps, key=lambda s: s["started_at"])
    joined = [s for s in steps if s["source"] == "proxy" and "gateway" in s["detail"]]
    # Two identical model-side steps: the record joins the nearest in time, and only that one.
    assert [s["id"] for s in joined] == ["tool:toolu_2"] and joined[0]["status"] == "denied"
    assert "no grant" in joined[0]["detail"]["reason"]
    alone = [s for s in steps if s["source"] == "gateway"]
    assert len(alone) == 4 and {s["name"] for s in alone} == {"mail/send", "mail/resend"}
    assert all(s["ref"]["gateway_call"] and s["agent"] == "sender" for s in alone)
    assert build_steps([], [], model, [])["summary"]["steps"] == 2  # unchanged without gateway records


def test_a_session_with_only_gateway_calls_has_a_timeline_and_an_export(proxy, settings):
    c, _ = ledger(proxy)
    assert call(c, order="7332").status_code == 200 and call(c, "refund", order="7332").status_code == 200
    # It is in the session list, counted in tool calls, under the agent that made them.
    for query in ("", "?q=mission", "?q=support"):
        (listed,) = c.get("/api/sessions" + query, headers=ADMIN).json()
        assert (listed["session_id"], listed["call_count"], listed["event_count"]) == ("mission-1", 0, 2), query
        assert (listed["source"], listed["agent_name"]) == ("gateway", "support"), query
        assert listed["started_at"] < listed["last_call_at"]
    assert c.get("/api/sessions?q=nobody", headers=ADMIN).json() == []
    steps = c.get("/api/traces/mission-1/steps", headers=ADMIN).json()
    assert [(s["name"], s["status"], s["source"]) for s in steps["steps"]] == [
        ("shop/lookup", "ok", "gateway"), ("shop/refund", "denied", "gateway")]
    assert steps["summary"]["sources"] == ["gateway"]
    export = c.get("/export/mission-1", headers=ADMIN).json()
    rows = export["gateway_tool_calls"]
    assert [r["outcome"] for r in rows] == ["delivered", "denied"] and export["calls"] == []
    assert export["session"]["gateway_tool_call_count"] == 2 and export["session"]["started_at"] == rows[0]["timestamp"]
    covered = json.dumps({"calls": [], "gateway_tool_calls": rows}, sort_keys=True, default=str)
    assert export["export"]["integrity"] == "sha256:" + hashlib.sha256(covered.encode()).hexdigest()
    assert export["export"]["integrity_covers"] == ["calls", "gateway_tool_calls"]
    report = c.get("/export/mission-1/report", headers=ADMIN).text
    assert "Tool gateway records (2)" in report and "shop/refund" in report and "no grant for it" in report
    assert "<code>calls</code> and <code>gateway_tool_calls</code>" in report
    assert c.get("/export/mission-none", headers=ADMIN).status_code == 404
    assert c.get("/api/sessions/mission-none/gateway-calls", headers=ADMIN).status_code == 404


def test_export_tag_is_unchanged_for_a_session_without_gateway_records():
    calls = [{"action_id": "a1", "timestamp": "2026-01-01T00:00:00+00:00", "model_id": "gpt-4o", "cost_usd": 0.1}]
    export = build_export("s", calls)
    assert export["export"]["integrity"] == "sha256:" + hashlib.sha256(
        json.dumps(calls, sort_keys=True, default=str).encode()).hexdigest()
    assert export["export"]["integrity_covers"] == ["calls"] and export["gateway_tool_calls"] == []
    tagged = build_export("s", calls, [gateway_row(at="2026-01-01T00:00:01+00:00")])
    assert tagged["export"]["integrity"] != export["export"]["integrity"]
    assert tagged["session"]["ended_at"] == "2026-01-01T00:00:01+00:00"


def ask(client, **arguments):
    reply = client.post("/mcp", headers=ADMIN, json=rpc(name="get_tool_calls", arguments=arguments)).json()
    if "error" in reply:
        return reply["error"]["message"]
    text = reply["result"]["content"][0]["text"]
    return json.loads(text) if text.startswith("[") else text


def test_query_server_reads_and_searches_gateway_records(proxy, settings):
    c, _ = ledger(proxy)
    assert call(c, order="7332").status_code == 200 and call(c, "refund", order="81").status_code == 200
    summary = ask(c, session_id="mission-1")
    assert [r["outcome"] for r in summary] == ["delivered", "denied"]
    assert "arguments" not in summary[0] and summary[0]["withheld_bytes"]["arguments"] > 0
    full = ask(c, session_id="mission-1", include_content=True)
    assert full[0]["arguments"] == {"order": "7332"} and "order 7332" in json.dumps(full[0]["result"])
    assert [r["tool"] for r in ask(c, query="REFUND")] == ["refund"]          # case does not matter
    assert [r["tool"] for r in ask(c, query="7332")] == ["lookup"]             # inside arguments and results
    assert ask(c, query="nothing-like-this") == "No tool gateway records found"
    assert ask(c, session_id="other") == "No tool gateway records found"
    assert "not both" in ask(c) and "not both" in ask(c, session_id="mission-1", query="x")
    tools = c.post("/mcp", headers=ADMIN, json=rpc("tools/list")).json()["result"]["tools"]
    assert "get_tool_calls" in {t["name"] for t in tools}


def test_search_is_newest_first_and_pages_without_gaps(proxy, settings):
    c, _ = ledger(proxy)
    store, at = c.app.state.store, time.time()
    for n in range(130):
        # Several rows share a timestamp, so paging must break ties by id.
        c.portal.call(store.save_gateway_call, gateway_row(arguments={"n": n}, at=at - n // 3))
    first = c.portal.call(store.search_gateway_calls, "send", 50)
    seen, before = list(first), (first[-1]["timestamp_unix"], first[-1]["id"])
    while True:
        page = c.portal.call(lambda cursor=before: store.search_gateway_calls("send", 50, before=cursor))
        seen += page
        if len(page) < 50:
            break
        before = (page[-1]["timestamp_unix"], page[-1]["id"])
    assert len(seen) == len({r["id"] for r in seen}) == 130
    assert [r["timestamp_unix"] for r in seen] == sorted((r["timestamp_unix"] for r in seen), reverse=True)
    limited = c.get("/api/gateway-calls?q=send&limit=7", headers=ADMIN).json()
    assert [r["id"] for r in limited] == [r["id"] for r in seen[:7]]
    assert c.get("/api/gateway-calls?q=", headers=ADMIN).json() == []
    assert c.get("/api/gateway-calls?q=send").status_code == 401


def test_a_scoped_person_sees_only_their_projects_records(world):
    client = world[0]
    store, at = client.app.state.store, time.time()
    # Newest first: 60 records in another project's session, then the two this person may see.
    for n in range(60):
        client.portal.call(store.save_gateway_call, gateway_row(at=at - n, session_id="s-beta"))
    client.portal.call(store.save_gateway_call, gateway_row(at=at - 100, session_id="s-alpha"))
    client.portal.call(store.save_gateway_call, gateway_row(at=at - 101, session_id="tools-only", run_id="run-alpha"))
    client.portal.call(store.save_gateway_call, gateway_row(at=at - 102, session_id="tools-only-b", run_id="run-beta"))
    client.portal.call(store.save_gateway_call, gateway_row(at=at - 103, session_id=None))
    erin = test_scope._erin(world)
    # The session list shows a tools-only session through the project of its run.
    assert sorted(s["session_id"] for s in erin.get("/api/sessions").json()) == ["s-alpha", "s-inherit", "tools-only"]
    # A full page of hidden rows does not hide the visible ones behind it.
    found = erin.get("/api/gateway-calls?q=send&limit=5").json()
    assert [r["session_id"] for r in found] == ["s-alpha", "tools-only"]
    assert len(erin.get("/api/sessions/s-alpha/gateway-calls").json()) == 1
    assert len(erin.get("/api/sessions/tools-only/gateway-calls").json()) == 1
    for hidden in ("s-beta", "tools-only-b", "s-none"):
        assert erin.get(f"/api/sessions/{hidden}/gateway-calls").status_code == 404, hidden
        assert erin.get(f"/export/{hidden}").status_code == 404, hidden
    assert len(erin.get("/export/s-alpha").json()["gateway_tool_calls"]) == 1
    steps = erin.get("/api/traces/s-alpha/steps").json()["steps"]
    assert [s["source"] for s in steps if "gateway" in s["detail"]] == ["gateway"]
    assert erin.get("/api/traces/tools-only-b/steps").status_code == 404


def test_erasure_and_retention_cover_the_record(proxy, settings):
    c, _ = ledger(proxy)
    assert call(c, order="1").status_code == 200
    assert call(c, labels={"x-agenticledger-session-id": "mission-2", "x-agenticledger-user-id": "omar"},
                order="2").status_code == 200
    assert call(c, labels={"x-agenticledger-session-id": "mission-3"}, order="3").status_code == 200
    store = c.app.state.store
    erased = c.delete("/api/sessions/mission-1", headers=ADMIN)
    assert erased.status_code == 200 and erased.json()["gateway_calls_deleted"] == 1
    assert c.get(RECORDS, headers=ADMIN).status_code == 404
    assert c.delete("/api/users/omar", headers=ADMIN).json()["gateway_calls_deleted"] == 1
    assert [r["session_id"] for r in c.get("/api/gateway-calls?q=lookup", headers=ADMIN).json()] == ["mission-3"]
    # An answer that arrives after erasure cannot bring the row back.
    late = c.portal.call(lambda: store.finish_gateway_call(
        str(uuid.uuid4()), outcome="delivered", reason=None, result={"content": []}, latency_ms=5, truncated=False))
    assert late == 0
    c.portal.call(store.purge_older_than, time.time() + 60)
    assert c.get("/api/gateway-calls?q=lookup", headers=ADMIN).json() == []


def test_telemetry_span_follows_the_mcp_conventions(proxy, settings, monkeypatch):
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import SpanKind, StatusCode

    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel, "_tracer", provider.get_tracer("test"))
    c, _ = ledger(proxy)
    assert call(c, order="7332").status_code == 200 and call(c, "refund", order="7332").status_code == 200
    h = {**bearer(grant(c)), **MISSION}
    assert c.post(MCP, headers=h, json=rpc("resources/read", uri="file:///orders/7332")).status_code == 200
    ok, denied, read = exporter.get_finished_spans()
    assert ok.name == "tools/call lookup" and ok.kind is SpanKind.SERVER and ok.status.status_code is StatusCode.UNSET
    assert ok.attributes["mcp.method.name"] == "tools/call" and ok.attributes["gen_ai.operation.name"] == "execute_tool"
    assert ok.attributes["gen_ai.tool.name"] == "lookup" and ok.attributes["jsonrpc.request.id"] == "req"
    assert ok.attributes["agenticledger.session_id"] == "mission-1" and "error.type" not in ok.attributes
    assert denied.attributes["error.type"] == "access_denied" and denied.status.status_code is StatusCode.ERROR
    assert (ok.attributes["agenticledger.issuer"], ok.attributes["agenticledger.decided_by"]) == (
        "agenticledger", ("grants",))
    # No kept session was used, and the attribute says so by being empty.
    assert ok.attributes["agenticledger.tool_session"] == ""
    # One trace per session, shared with the session's model calls.
    assert ok.context.trace_id == denied.context.trace_id == otel._uuid_to_trace_id("mission-1")
    # Content and resource addresses stay in the ledger.
    assert read.name == "resources/read" and "orders/7332" not in json.dumps(dict(read.attributes))
    assert not any("arguments" in key or "result" in key for span in (ok, denied) for key in span.attributes)


def test_a_call_cut_by_a_stop_is_recorded_as_interrupted(proxy, settings):
    c, sent = ledger(proxy)
    inner = tool_server()

    def interrupt(request):
        # The stop arrives while the gateway is still greeting the tool server, before the call itself.
        if request.method == "POST" and json.loads(request.content).get("method") == "initialize":
            c.app.state.stop_generation += 1
        return inner(request)

    seen = []
    c.app.state.agents.transport = httpx.MockTransport(lambda request: seen.append(request) or interrupt(request))
    assert call(c, order="7332").status_code == 403
    (row,) = c.get(RECORDS, headers=ADMIN).json()
    assert (row["tool"], row["outcome"], row["reason"]) == ("lookup", "stopped", "interrupted")
    assert not any(json.loads(r.content).get("method") == "tools/call" for r in seen if r.content)


def test_a_refusal_stands_when_its_record_cannot_be_written(proxy, settings):
    c, sent = ledger(proxy)
    store = c.app.state.store

    async def broken(row):
        raise OSError("disk full")

    store.save_gateway_call = broken
    refused = call(c, "refund", order="7332")
    assert refused.json()["error"]["message"] == "Access denied." and not sent
    # The missing record is counted where an operator looks.
    assert c.get("/readyz").json()["gateway_record_failures"] == 1
    assert "agenticledger_gateway_record_failures_total 1" in c.get("/metrics", headers=ADMIN).text
