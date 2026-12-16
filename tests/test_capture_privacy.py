"""All stored copies follow the same content policy, including error and event paths."""

import httpx2 as httpx
import pytest

from agenticledger.proxy.redact import Redactor

from .conftest import openai_response
from .test_otlp import _genai_span

_PRIVATE = "synthetic@example.test"
_CHAT = {"model": "gpt-4o", "messages": [{"role": "user", "content": "synthetic"}]}


@pytest.mark.parametrize("level", ["full", "metadata"])
def test_hook_and_span_content_follows_capture_policy(proxy, level):
    redactor = Redactor(categories=["email"]) if level == "full" else None
    client = proxy(capture_level=level, redactor=redactor)
    for event in (
        {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file": _PRIVATE},
         "tool_response": _PRIVATE, "cwd": _PRIVATE},
        {"hook_event_name": "UserPromptSubmit", "prompt": _PRIVATE},
        {"hook_event_name": "PostToolUseFailure", "tool_name": "Read", "error": _PRIVATE},
    ):
        assert client.post("/v1/hooks/claude-code", json={"session_id": "h", **event}).is_success
    events = client.get("/api/sessions/h/events").json()
    assert len(events) == 3 and events[0]["tool_name"] == "Read"
    assert _PRIVATE not in str(events)
    if level == "metadata":
        assert events[0]["tool_input"] is None and events[0]["tool_response"] is None
        assert events[1]["detail"] is None and events[2]["reason"] is None
    else:
        assert events[1]["detail"]["prompt"] == "[REDACTED:email]"

    payload = _genai_span(errored=True)
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    spans[0]["status"]["message"] = _PRIVATE
    spans.append({"spanId": "tool", "traceId": spans[0]["traceId"], "name": "Read",
                  "attributes": [{"key": key, "value": {"stringValue": value}}
                                 for key, value in (("gen_ai.operation.name", "execute_tool"),
                                                    ("gen_ai.tool.call.arguments", _PRIVATE),
                                                    ("gen_ai.tool.call.result", _PRIVATE),
                                                    ("custom", _PRIVATE))]})
    assert client.post("/v1/traces", json=payload).is_success
    event, = client.get("/api/sessions/otlp-conv-1/events").json()
    call, = client.get("/session/otlp-conv-1").json()
    assert _PRIVATE not in str(event) and _PRIVATE not in str(call)
    assert call["status_code"] == 500 and event["tool_name"] == "Read"


@pytest.mark.parametrize("level", ["full", "metadata"])
def test_tool_schemas_and_provider_error_bodies_follow_capture_policy(proxy, level):
    def fail(_):
        return httpx.Response(503, json={"error": {"message": _PRIVATE}})

    redactor = Redactor(categories=["email"]) if level == "full" else None
    client = proxy(handler=fail, capture_level=level, redactor=redactor)
    tool = {"type": "function", "function": {"name": "read", "description": _PRIVATE}}
    response = client.post("/v1/chat/completions", json={**_CHAT, "tools": [tool]})
    assert _PRIVATE in response.text
    row = client.get("/explain/" + response.headers["x-agenticledger-action-id"]).json()
    assert row["error_detail"].startswith("transient:")
    assert _PRIVATE not in str(row)
    if level == "metadata":
        assert row["tools"] is None


def test_replay_content_is_redacted_and_erased_with_the_original(proxy):
    client = proxy(handler=lambda _: httpx.Response(200, json=openai_response(_PRIVATE)),
                   redactor=Redactor(categories=["email"]), replay_api_key="synthetic")
    original = client.post("/v1/chat/completions", json=_CHAT,
                           headers={"x-agenticledger-user-id": "a"})
    response = client.post("/api/replay", json={"action_id": original.headers["x-agenticledger-action-id"]})
    assert response.status_code == 200
    copy = response.json()["replay"]["action_id"]
    assert _PRIVATE not in client.get(f"/explain/{copy}").text
    assert client.delete("/api/users/a").json()["deleted"] == 2
    assert client.get(f"/explain/{copy}").status_code == 404


def test_erasure_while_replay_in_flight_prevents_late_copies(proxy):
    import asyncio
    import threading

    client = proxy(handler=lambda _: httpx.Response(200, json=openai_response()),
                   replay_targets={"openai": {"url": "http://upstream.test", "key": "synthetic"}})
    for _ in range(2):
        assert client.post("/v1/chat/completions", json=_CHAT, headers={
            "x-agenticledger-session-id": "erase-me", "x-agenticledger-user-id": "a"}).is_success
    started, release = threading.Event(), threading.Event()
    sent = []

    async def slow_step(request):
        sent.append(request)
        started.set()
        await asyncio.to_thread(release.wait, 5)
        return httpx.Response(200, json=openai_response(_PRIVATE))

    client.app.state.replay_clients["openai"] = httpx.AsyncClient(
        transport=httpx.MockTransport(slow_step), base_url="http://upstream.test")
    job = client.post("/api/replay/batch", json={"session_id": "erase-me", "model": "gpt-4o"}).json()
    try:
        assert started.wait(5)
        assert client.delete("/api/users/a").json()["deleted"] == 2
    finally:
        release.set()

    async def finished():
        for _ in range(250):
            if client.app.state.replay_jobs.get(job["job_id"], {}).get("status") != "running":
                return
            await asyncio.sleep(.02)
        pytest.fail("replay did not finish")

    client.portal.call(finished)
    assert len(sent) == 1
    assert client.get("/session/" + job["replay_session_id"]).status_code == 404
    assert client.get("/api/replay/jobs/" + job["job_id"]).status_code == 404


def test_deleting_a_session_removes_its_replay_copy(proxy):
    client = proxy(handler=lambda _: httpx.Response(200, json=openai_response(_PRIVATE)),
                   replay_api_key="synthetic")
    original = client.post("/v1/chat/completions", json=_CHAT, headers={"x-agenticledger-session-id": "original"})
    result = client.post("/api/replay", json={"action_id": original.headers["x-agenticledger-action-id"]})
    copy = result.json()["replay"]["action_id"]
    assert client.delete("/api/sessions/original").json()["calls_deleted"] == 2
    assert client.get(f"/explain/{copy}").status_code == 404


def test_erasure_waits_for_previously_queued_captures(proxy):
    import asyncio

    client = proxy(handler=lambda _: httpx.Response(200, json=openai_response()),
                   async_capture=True)
    store = client.app.state.store
    save = store.save

    async def delayed(*args, **kwargs):
        await asyncio.sleep(.05)
        await save(*args, **kwargs)

    store.save = delayed
    result = client.post("/v1/chat/completions", json=_CHAT, headers={"x-agenticledger-user-id": "former"})
    assert client.delete("/api/users/former").json()["calls_deleted"] == 1
    assert client.get("/explain/" + result.headers["x-agenticledger-action-id"]).status_code == 404
