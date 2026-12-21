"""Server-owned destinations. Build a fresh wire request for every attempt."""
import asyncio
import json
import re
import time
import uuid
from typing import Literal
from urllib.parse import quote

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
    provider: Literal["openai", "anthropic", "gemini", "bedrock", "local"]
    key_env: str | None = Field(default=None, pattern="^AGENTICLEDGER_MODEL_SECRET_[A-Z0-9_]{1,96}$")
    port: int | None = Field(default=None, ge=1, le=65535)


def converse(body):
    data = {"messages": [], "inferenceConfig": {"maxTokens": body["max_tokens"]}}
    if "temperature" in body:
        data["inferenceConfig"]["temperature"] = body["temperature"]
    for m in body["messages"]:
        content = [{"text": m["content"]}]
        if m["role"] == "system":
            data["system"] = content
        else:
            data["messages"].append({"role": m["role"], "content": content})
    return data


def translate(name, data, bedrock):
    usage = data["usage"]
    if bedrock:
        blocks = data["output"]["message"]["content"]
        if not all(set(b) == {"text"} for b in blocks):
            raise ValueError()
        text = "".join(b["text"] for b in blocks)
        incoming, outgoing = usage["inputTokens"], usage["outputTokens"]
        finish = {"end_turn": "stop", "max_tokens": "length", "stop_sequence": "stop"}.get(data["stopReason"])
    else:
        choice, = data["choices"]
        message = choice["message"]
        if message.get("tool_calls") or message.get("function_call") or message.get("refusal"):
            raise ValueError()
        text = message["content"]
        incoming, outgoing = usage["prompt_tokens"], usage["completion_tokens"]
        finish = choice["finish_reason"]
    if (finish not in ("stop", "length") or not isinstance(text, str) or not text.strip()
            or len(text) > 131072 or any(type(n) is not int or not 0 <= n <= 10**8 for n in (incoming, outgoing))):
        raise ValueError()
    text.encode()
    return {"id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion", "model": name,
            "created": int(time.time()), "choices": [{"index": 0, "finish_reason": finish,
            "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": incoming, "completion_tokens": outgoing, "total_tokens": incoming + outgoing}}


class Transport:
    def __init__(self, models, mock):
        self.models = models
        self.mock = mock
        self.keys = {}
        self.health = {}
        self.signer = None
        for name, spec in models.items():
            if (spec.provider == "local") != bool(spec.port):
                raise ValueError("Only local models require a loopback port.")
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

    async def request(self, name, body=None):
        spec = self.models[name]
        provider = spec.provider
        method = "GET" if body is None else "POST"
        headers = {"accept": "application/json", "accept-encoding": "identity"}
        if body is not None:
            headers["content-type"] = "application/json"
        if provider == "bedrock":
            if body is None:
                url = f"https://bedrock.{self.signer.region}.amazonaws.com/foundation-models"
            else:
                url = self.signer.endpoint + "/model/" + quote(name, safe="") + "/converse"
                body = converse(body)
        else:
            base = _BASE.get(provider, f"http://127.0.0.1:{spec.port}/v1")
            url = base + ("/models" if body is None else "/chat/completions")
            if self.keys[name]:
                headers["authorization"] = "Bearer " + self.keys[name]
            if provider == "anthropic" and body is None:
                headers.pop("authorization", None)
                headers.update({"x-api-key": self.keys[name] or "", "anthropic-version": "2023-06-01"})
        content = b"" if body is None else json.dumps(body, allow_nan=False).encode()
        if provider == "bedrock":
            headers = await asyncio.to_thread(self.signer.sign, method, url, headers, content)
        request = httpx.Request(method, url, headers=headers, content=content)
        response = await self.client.send(request, stream=True)
        try:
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
            return 200, translate(name, data, provider == "bedrock")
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
