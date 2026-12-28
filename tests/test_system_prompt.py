"""The system prompt is recorded whatever shape it was sent in, and calls
recorded before that show it too.

The upstream is simulated. Nothing here reaches a network.
"""
import json

import httpx2 as httpx
import pytest

from agenticledger.proxy.normalize import content_text, system_text, with_system_prompt
from agenticledger.proxy.providers.anthropic import AnthropicProvider
from agenticledger.proxy.providers.openai import OpenAIProvider
from agenticledger.proxy.providers.responses import ResponsesProvider

from .conftest import openai_response

USER = {"role": "user", "content": "hi"}
PARTS = [{"type": "text", "text": "Be brief."}, {"type": "text", "text": "Be kind."}]

CHAT_SHAPES = [
    ("one string", [{"role": "system", "content": "Be brief."}, USER], "Be brief."),
    ("text parts", [{"role": "system", "content": PARTS}, USER], "Be brief.\nBe kind."),
    ("developer role", [{"role": "developer", "content": "Be brief."}, USER], "Be brief."),
    ("developer parts", [{"role": "developer", "content": PARTS}, USER], "Be brief.\nBe kind."),
    ("not first", [USER, {"role": "system", "content": "Be brief."}], "Be brief."),
    ("first of two", [{"role": "system", "content": "One."}, USER,
                      {"role": "system", "content": "Two."}], "One."),
    ("none sent", [USER], None),
    ("empty text", [{"role": "system", "content": ""}, USER], None),
    ("parts without text", [{"role": "system", "content": [{"type": "image_url"}]}, USER], None),
]


@pytest.mark.parametrize("name,messages,expected", CHAT_SHAPES, ids=[c[0] for c in CHAT_SHAPES])
def test_chat_completions_reads_every_shape(name, messages, expected):
    request = OpenAIProvider().normalize_request(
        {"model": "gpt-4o", "messages": messages}, "/v1/chat/completions")
    assert request.system_prompt == expected


RESPONSES_SHAPES = [
    ("instructions", {"instructions": "Be brief.", "input": "hi"}, "Be brief."),
    ("system in input", {"input": [{"role": "system", "content": "Be brief."}, USER]}, "Be brief."),
    ("developer parts in input",
     {"input": [{"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "Be brief."}]},
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]}, "Be brief."),
    ("instructions win", {"instructions": "Top.",
                          "input": [{"role": "developer", "content": "Inside."}, USER]}, "Top."),
    ("none sent", {"input": "hi"}, None),
    ("items that are not messages", {"input": [{"type": "function_call_output", "output": "x"}]}, None),
]


@pytest.mark.parametrize("name,body,expected", RESPONSES_SHAPES, ids=[c[0] for c in RESPONSES_SHAPES])
def test_the_responses_api_reads_every_shape(name, body, expected):
    request = ResponsesProvider().normalize_request({"model": "gpt-5", **body}, "/v1/responses")
    assert request.system_prompt == expected


@pytest.mark.parametrize("body,expected", [
    ({"system": "Be brief.", "messages": [USER]}, "Be brief."),
    ({"system": PARTS, "messages": [USER]}, "Be brief.\nBe kind."),
    ({"messages": [{"role": "system", "content": PARTS}, USER]}, "Be brief.\nBe kind."),
    ({"messages": [USER]}, None),
])
def test_anthropic_messages_reads_every_shape(body, expected):
    request = AnthropicProvider().normalize_request({"model": "claude-opus-4-5", **body}, "/v1/messages")
    assert request.system_prompt == expected


@pytest.mark.parametrize("content,expected", [
    ("plain", "plain"), (["a", {"text": "b"}, {"type": "image"}, 7, None], "a\nb"),
    (None, ""), (5, ""), ({"text": "not a list"}, ""), ([{"text": 5}], ""),
])
def test_content_text_never_raises_on_an_odd_shape(content, expected):
    assert content_text(content) == expected


@pytest.mark.parametrize("messages", [None, "text", 5, {}, [None, "x", 5, {"role": 3}]])
def test_system_text_never_raises_on_an_odd_shape(messages):
    assert system_text(messages) is None


def test_an_old_record_shows_the_prompt_its_messages_held():
    old = {"system_prompt": None, "messages": [{"role": "developer", "content": PARTS}, USER]}
    assert with_system_prompt(old)["system_prompt"] == "Be brief.\nBe kind."


def test_a_recorded_prompt_is_left_as_it_was():
    row = {"system_prompt": "Recorded.", "messages": [{"role": "system", "content": "Other."}]}
    assert with_system_prompt(row)["system_prompt"] == "Recorded."


@pytest.mark.parametrize("row", [
    {"system_prompt": None, "messages": []},          # the metadata capture level
    {"system_prompt": None, "messages": None},
    {"system_prompt": None, "messages": [USER]},
    {"action_id": "a"},                                # a read that did not select messages
])
def test_a_record_with_no_prompt_stays_empty(row):
    assert with_system_prompt(dict(row)).get("system_prompt") is None


def _send(client, path, body, session):
    return client.post(path, content=json.dumps(body).encode(),
                       headers={"content-type": "application/json",
                                "x-agenticledger-session-id": session})


@pytest.mark.parametrize("name,messages,expected", CHAT_SHAPES[:5], ids=[c[0] for c in CHAT_SHAPES[:5]])
def test_the_session_shows_the_prompt_for_a_real_call(proxy, name, messages, expected):
    client = proxy(handler=httpx.Response(200, json=openai_response()))
    assert _send(client, "/v1/chat/completions", {"model": "gpt-4o", "messages": messages},
                 "shapes").status_code == 200
    calls = client.get("/session/shapes").json()
    assert [c["system_prompt"] for c in calls] == [expected]


def test_the_metadata_capture_level_still_records_no_prompt(proxy):
    client = proxy(handler=httpx.Response(200, json=openai_response()), capture_level="metadata")
    _send(client, "/v1/chat/completions",
          {"model": "gpt-4o", "messages": [{"role": "developer", "content": "Secret."}, USER]}, "meta")
    calls = client.get("/session/meta").json()
    assert [c["system_prompt"] for c in calls] == [None] and "Secret." not in json.dumps(calls)


def test_an_empty_system_message_does_not_hide_the_real_one():
    messages = [{"role": "system", "content": ""}, {"role": "developer", "content": "Be brief."}, USER]
    assert system_text(messages) == "Be brief."


def test_responses_instructions_given_as_a_list_of_items_are_read():
    body = {"model": "gpt-5", "input": "hi",
            "instructions": [{"type": "message", "role": "developer",
                              "content": [{"type": "input_text", "text": "Be brief."}]}]}
    assert ResponsesProvider().normalize_request(body, "/v1/responses").system_prompt == "Be brief."


# ── Old records, read through the store ──────────────────────────────────────

def _old_row(messages):
    return {"action_id": "a", "timestamp": 1787432346.0, "system_prompt": None,
            "messages": json.dumps(messages), "tools": None, "tool_calls": None,
            "tool_results": None, "pricing_evidence": None, "cost_usd": 0.1, "error_detail": None}


@pytest.mark.parametrize("decode", ["_sqlite_row", "_pg_row"])
def test_each_database_reads_an_old_records_prompt_back(decode):
    from agenticledger.proxy import store
    row = getattr(store, decode)(_old_row([{"role": "developer", "content": PARTS}, USER]))
    assert row["system_prompt"] == "Be brief.\nBe kind."
    assert getattr(store, decode)(_old_row([USER]))["system_prompt"] is None


def test_an_old_record_in_a_real_database_shows_its_prompt_and_is_not_rewritten(proxy, tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    client = proxy(handler=httpx.Response(200, json=openai_response()), dsn=f"sqlite:///{path}")
    _send(client, "/v1/chat/completions",
          {"model": "gpt-4o", "messages": [{"role": "developer", "content": PARTS}, USER]}, "old")
    assert client.get("/session/old").json()[0]["system_prompt"] == "Be brief.\nBe kind."
    with sqlite3.connect(path) as db:      # as the released version stored it
        db.execute("UPDATE llm_calls SET system_prompt = NULL")
    assert client.get("/session/old").json()[0]["system_prompt"] == "Be brief.\nBe kind."
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT system_prompt FROM llm_calls").fetchall() == [(None,)]


# ── Naming and replay read the same shapes ───────────────────────────────────

LIVE_BODIES = [
    {"messages": [{"role": "system", "content": "You are the billing agent."}, USER]},
    {"messages": [{"role": "system", "content": [{"type": "text", "text": "You are the billing agent."}]}, USER]},
    {"messages": [{"role": "developer", "content": "You are the billing agent."}, USER]},
    {"instructions": "You are the billing agent.", "input": "hi"},
    {"input": [{"role": "developer", "content": [{"type": "input_text", "text": "You are the billing agent."}]}, USER]},
]


@pytest.mark.parametrize("body", LIVE_BODIES)
def test_an_agent_is_named_the_same_live_and_from_its_old_record(body):
    from agenticledger.proxy.detect import detect_agent
    live = detect_agent({}, body)
    stored = detect_agent({}, {"system": "You are the billing agent.",
                               "messages": body.get("messages") or []})
    assert live["agent_name"] and live["agent_name"] == stored["agent_name"]


def test_a_developer_prompt_survives_a_replay_on_an_anthropic_model():
    from agenticledger.proxy.replay import _openai_to_anthropic
    _, sent = _openai_to_anthropic(
        {"messages": [{"role": "developer", "content": "Be brief."}, USER]}, "claude-opus-4-5")
    assert sent["system"] == "Be brief."
    assert all(m["role"] != "developer" for m in sent["messages"])
