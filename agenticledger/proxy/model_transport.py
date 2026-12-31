"""Server-owned destinations. Build a fresh wire request for every attempt."""
import asyncio
import json
import re
import time
import uuid
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx2 as httpx
from pydantic import Field

from .auth import secret_env
from .bedrock_auth import BedrockSigner
from .guardrails import Strict

_BASE = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}
_RETRY = {429, 502, 503, 504, 529}


class Model(Strict):
    provider: Literal["openai", "anthropic", "gemini", "bedrock", "local", "compatible"]
    key_env: str | None = Field(default=None, pattern="^AGENTICLEDGER_MODEL_SECRET_[A-Z0-9_]{1,96}$")
    port: int | None = Field(default=None, ge=1, le=65535)
    # Any other service that speaks OpenAI chat completions: its address up to and including /v1.
    url: str | None = Field(default=None, max_length=512)


def converse(body):
    data = {"messages": [], "inferenceConfig": {"maxTokens": body["max_tokens"]}}
    if "temperature" in body:
        data["inferenceConfig"]["temperature"] = body["temperature"]
    for m in body["messages"]:
        content = [{"text": m["content"]}] if m["content"] else []
        if m["role"] == "system":
            data["system"] = content
        elif m["role"] == "tool":
            result = {"toolResult": {"toolUseId": m["tool_call_id"], "content": [{"text": m["content"] or "(empty)"}]}}
            last = data["messages"][-1]
            # Every result of one turn belongs in one message.
            if last["role"] == "user" and "toolResult" in last["content"][0]:
                last["content"].append(result)
            else:
                data["messages"].append({"role": "user", "content": [result]})
        else:
            content += [{"toolUse": {"toolUseId": c["id"], "name": c["function"]["name"],
                                     "input": json.loads(c["function"]["arguments"] or "{}")}}
                        for c in m.get("tool_calls") or []]
            last = data["messages"][-1] if data["messages"] else None
            if last and last["role"] == m["role"]:    # the user speaks right after a tool result
                last["content"] += content
            else:
                data["messages"].append({"role": m["role"], "content": content})
    # Bedrock has no "none". A conversation that already used tools still has to describe them.
    choice = body.get("tool_choice")
    if body.get("tools") and (choice != "none" or any(m.get("tool_calls") for m in body["messages"])):
        data["toolConfig"] = {"tools": [{"toolSpec": {
            "name": t["function"]["name"], "description": t["function"].get("description") or t["function"]["name"],
            "inputSchema": {"json": t["function"].get("parameters") or {"type": "object", "properties": {}}}}}
            for t in body["tools"]]}
        if choice == "required":
            data["toolConfig"]["toolChoice"] = {"any": {}}
        elif isinstance(choice, dict):
            data["toolConfig"]["toolChoice"] = {"tool": {"name": choice["function"]["name"]}}
    return data


def _calls(asked, offered):
    """The tool calls in an answer, only for tools the request offered and with arguments that can be read."""
    calls = []
    for identifier, name, arguments in asked:
        if (name not in offered or not isinstance(identifier, str) or not identifier or len(calls) == 64
                or not isinstance(json.loads(arguments or "{}"), dict) or len(arguments) > 131072):
            raise ValueError()
        calls.append({"id": identifier, "type": "function",
                      "function": {"name": name, "arguments": arguments or "{}"}})
    return calls


def translate(name, data, bedrock, offered=()):
    usage = data["usage"]
    incoming, outgoing = ((usage["inputTokens"], usage["outputTokens"]) if bedrock else
                          (usage["prompt_tokens"], usage["completion_tokens"]))
    if any(type(n) is not int or not 0 <= n <= 10**8 for n in (incoming, outgoing)):
        raise ValueError()
    answer = {"id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion", "model": name,
              "created": int(time.time()),
              "usage": {"prompt_tokens": incoming, "completion_tokens": outgoing, "total_tokens": incoming + outgoing}}
    try:
        choice = _answer(data, bedrock, offered)
    except (ValueError, KeyError, TypeError, AttributeError):
        # The provider answered and billed the call. Its usage counts, whatever became of the answer.
        choice = {"index": 0, "finish_reason": "length", "message": {"role": "assistant", "content": "[unusable answer]"}}
        answer["unusable"] = True
    return {**answer, "choices": [choice]}


def _answer(data, bedrock, offered):
    if bedrock:
        blocks = data["output"]["message"]["content"]
        if not all(set(b) in ({"text"}, {"toolUse"}) for b in blocks):
            raise ValueError()
        text = "".join(b.get("text", "") for b in blocks)
        calls = _calls([(b["toolUse"]["toolUseId"], b["toolUse"]["name"], json.dumps(b["toolUse"]["input"]))
                        for b in blocks if "toolUse" in b], offered)
        finish = {"end_turn": "stop", "max_tokens": "length", "stop_sequence": "stop",
                  "tool_use": "tool_calls"}.get(data["stopReason"])
    else:
        choice, = data["choices"]
        message = choice["message"]
        if message.get("function_call") or message.get("refusal"):
            raise ValueError()
        calls = _calls([(c["id"], c["function"]["name"], c["function"]["arguments"])
                        for c in message.get("tool_calls") or []], offered)
        text = message.get("content") or "" if calls else message["content"]
        finish = choice["finish_reason"]
        if calls and finish == "stop":      # some services say stop beside a tool call
            finish = "tool_calls"
    # A cut-off answer may hold half a tool call, which nobody should run.
    if (finish not in ("stop", "length", "tool_calls") or (finish == "tool_calls") != bool(calls)
            or not isinstance(text, str) or (not text.strip() and not calls)
            or len(text) > 131072):
        raise ValueError()
    text.encode()
    return {"index": 0, "finish_reason": finish,
            "message": {"role": "assistant", "content": text or None, **({"tool_calls": calls} if calls else {})}}


class Transport:
    def __init__(self, models, mock):
        self.models = models
        self.mock = mock
        self.keys = {}
        self.health = {}
        self.refused = {}       # what a model was found not to take: "reasoning" beside tools, "temperature"
        self.signer = None
        for name, spec in models.items():
            if (spec.provider == "local") != bool(spec.port):
                raise ValueError("Only local models require a loopback port.")
            parts = urlsplit(spec.url or "")
            if (spec.provider == "compatible") != bool(spec.url) or (spec.url and (
                    parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                    or parts.query or parts.fragment)):
                raise ValueError("A compatible model needs url, an https address without a query or a user name.")
            if spec.provider == "bedrock":
                if spec.key_env:
                    raise ValueError("Use the AWS credential chain for Bedrock.")
                self.signer = self.signer or BedrockSigner.from_environment()
                if not self.signer or not re.fullmatch("[a-z0-9-]+", self.signer.region):
                    raise ValueError("Configure Bedrock credentials and region.")
            else:
                key = secret_env(spec.key_env) if spec.key_env else None
                if not key and not mock and spec.provider != "local":
                    raise ValueError(f"Missing provider credential for {name}.")
                if key and (not key.isascii() or not key.isprintable() or key.startswith("agl_")):
                    raise ValueError("Invalid provider credential.")
                self.keys[name] = key

    async def request(self, name, body=None, without=frozenset()):
        spec, sent = self.models[name], body
        provider = spec.provider
        method = "GET" if body is None else "POST"
        tools = set()
        headers = {"accept": "application/json", "accept-encoding": "identity"}
        if body is not None:
            headers["content-type"] = "application/json"
        if provider == "bedrock":
            if body is None:
                url = f"https://bedrock.{self.signer.region}.amazonaws.com/foundation-models"
            else:
                url = self.signer.endpoint + "/model/" + quote(name, safe="") + "/converse"
                tools = {t["function"]["name"] for t in body.get("tools") or []}
                body = converse(body)
        else:
            base = (spec.url.rstrip("/") if spec.url else
                    _BASE.get(provider, f"http://127.0.0.1:{spec.port}/v1"))
            if provider == "openai" and body is not None:
                # OpenAI's newer models refuse the old name for the same limit.
                body = {("max_completion_tokens" if k == "max_tokens" else k): v for k, v in body.items()}
            url = base + ("/models" if body is None else "/chat/completions")
            if self.keys[name]:
                headers["authorization"] = "Bearer " + self.keys[name]
            if provider == "anthropic" and body is None:
                headers.pop("authorization", None)
                headers.update({"x-api-key": self.keys[name] or "", "anthropic-version": "2023-06-01"})
        offered = {t["function"]["name"] for t in (body or {}).get("tools") or []} if provider != "bedrock" else tools
        if body is not None and provider != "bedrock":
            without = without | self.refused.get(name, frozenset())
            if "reasoning" in without and offered:
                body = {**body, "reasoning_effort": "none"}
            if "temperature" in without:
                body = {k: v for k, v in body.items() if k != "temperature"}
        content = b"" if body is None else json.dumps(body, allow_nan=False).encode()
        if provider == "bedrock":
            headers = await asyncio.to_thread(self.signer.sign, method, url, headers, content)
        request = httpx.Request(method, url, headers=headers, content=content)
        response = await self.client.send(request, stream=True)
        try:
            if response.status_code == 400 and body is not None and provider in ("openai", "anthropic"):
                # Newer models refuse a temperature, and OpenAI's refuse tools beside reasoning in chat
                # completions. A refused request was not run, so asking again without it is safe.
                # Remembered once it worked, so the next request is not refused first.
                said = bytearray()
                async for chunk in response.aiter_bytes():
                    said.extend(chunk[:65536])
                    if len(said) > 65536:
                        break
                named = set()
                if provider == "openai" and offered and "reasoning_effort" not in body and b"reasoning_effort" in said:
                    named.add("reasoning")
                if "temperature" in body and b"temperature" in said:
                    named.add("temperature")
                if named:
                    await response.aclose()
                    status, value = await self.request(name, sent, without | named)
                    if status == 200:
                        self.refused[name] = self.refused.get(name, frozenset()) | named
                    return status, value
            if response.status_code != 200:
                return response.status_code, None
            buf = bytearray()
            async for chunk in response.aiter_bytes():
                if len(buf) + len(chunk) > 4_194_304:
                    raise ValueError()
                buf.extend(chunk)
            data = json.loads(buf)
            if body is None:
                if not isinstance(data, dict) or not any(isinstance(data.get(k), list)
                                                      for k in ("data", "modelSummaries", "models")):
                    raise ValueError()
                return 200, None
            return 200, translate(name, data, provider == "bedrock", offered)
        finally:
            await response.aclose()

    async def attempt(self, name, body=None):
        start = time.monotonic()
        retry = False
        try:
            status, value = await asyncio.wait_for(self.request(name, body), 60 if body else 8)
            retry = status in _RETRY
        except (httpx.ConnectError, httpx.ConnectTimeout):
            status, value, retry = 502, None, True
        except Exception:
            # Ambiguous read, signing or format failure. Never replay or expose upstream details.
            status, value = 502, None
        elapsed = round((time.monotonic() - start) * 1000, 2)
        self.health[name] = dict(status=status, latency_ms=elapsed, probe=body is None, at=time.time())
        return status, value, retry, elapsed
