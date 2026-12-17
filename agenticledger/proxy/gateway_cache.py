"""Small, private, per-worker semantic cache for explicitly opted-in FAQ calls."""
import asyncio
import hashlib
import json
import math
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass

import httpx2 as httpx

_ALLOWED = {"model", "temperature", "messages", "stream", "max_tokens", "max_completion_tokens"}
# Even a high similarity score can hide a changed quantity or a negation.
_SENSITIVE = re.compile(r"\S*\d\S*|\b(?:no|not|never|without|cannot|\w+n['’]t)\b", re.I)


@dataclass
class Lookup:
    generation: int
    scope: bytes
    vector: tuple
    answer: str = ""


def _eligible(request, body):
    headers = request.headers
    if (headers.get("x-agenticledger-cache") != "semantic" or request.url.query
            or not headers.get("x-agenticledger-session-id", "").strip()
            or not headers.get("x-agenticledger-user-id", "").strip()
            or not any(headers.get(h, "").strip() for h in ("authorization", "x-api-key", "x-agenticledger-ingest-key"))
            or any(h in headers for h in ("idempotency-key", "cache-control", "cookie"))
            or body.keys() - _ALLOWED or body.get("stream", False) is not False
            or type(body.get("temperature")) not in (int, float) or body["temperature"] != 0):
        return None
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) != 1:
        return None
    message = messages[0]
    if not isinstance(message, dict) or set(message) != {"role", "content"} or message["role"] != "user":
        return None
    text = message["content"]
    if isinstance(text, str) and text.strip() and len(text) <= 2048:
        return text


def _unit(values):
    if (not isinstance(values, list) or not 1 <= len(values) <= 4096
            or not all(type(n) in (float, int) and math.isfinite(n) for n in values)):
        raise ValueError
    norm = math.hypot(*values)
    if not norm or not math.isfinite(norm):
        raise ValueError
    return tuple(n / norm for n in values)


class SemanticCache:
    def __init__(self, config):
        if not isinstance(config, dict) or config.keys() - {"port", "model", "threshold", "ttl_seconds", "capacity"}:
            raise ValueError("Invalid gateway cache configuration.")
        self.model = config.get("model")
        self.port = config.get("port")
        self.threshold = config.get("threshold", 0.99)
        self.ttl = config.get("ttl_seconds", 60)
        self.capacity = config.get("capacity", 128)
        if (not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 256
                or type(self.port) is not int or not 1 <= self.port <= 65535
                or type(self.threshold) not in (float, int) or not 0.9 <= self.threshold <= 1
                or type(self.ttl) is not int or not 1 <= self.ttl <= 3600
                or type(self.capacity) is not int or not 1 <= self.capacity <= 1024):
            raise ValueError("Invalid gateway embedding model, local port, similarity threshold, TTL or capacity.")
        self.generation = 0
        self.entries = OrderedDict()

    async def embed(self, text):
        # No proxy environment, redirects, inbound headers or shared cookies.
        async with httpx.AsyncClient(trust_env=False, timeout=1.0) as client:
            response = await client.post(f"http://127.0.0.1:{self.port}/v1/embeddings",
                                         json={"model": self.model, "input": text})
            response.raise_for_status()
            row, = response.json()["data"]
            return _unit(row["embedding"])

    async def lookup(self, request, body, plan):
        text = _eligible(request, body)
        if not text:
            return None
        generation = self.generation
        # Include all caller credentials, tenant metadata and generation options.
        options = {k: v for k, v in body.items() if k != "messages"}
        headers = [(k.hex(), v.hex()) for k, v in request.headers.raw if k.lower() != b"content-length"]
        scope = hashlib.sha256(json.dumps([headers, options, request.url.path, plan.model,
                                           _SENSITIVE.findall(text)], sort_keys=True).encode()).digest()
        try:
            vector = await asyncio.wait_for(self.embed(text), timeout=1.5)
        except (httpx.HTTPError, asyncio.TimeoutError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            plan.pool.stats["embedding_errors"] += 1
            return None
        if generation != self.generation:
            return None
        best, answer = self.threshold, ""
        for (key, old), (expiry, content, _) in self.entries.items():
            if key == scope and len(vector) == len(old) and expiry > time.monotonic():
                similarity = math.fsum(a * b for a, b in zip(vector, old, strict=True))
                if similarity >= best:
                    best, answer = similarity, content
        plan.cache = "hit" if answer else "miss"
        plan.pool.stats["hits" if answer else "misses"] += 1
        return Lookup(generation, scope, vector, answer)

    def remember(self, lookup, response):
        if (lookup.generation != self.generation or response.status_code != 200
                or "set-cookie" in response.headers or "no-store" in response.headers.get("cache-control", "").lower()):
            return
        try:
            data = response.json()
            choice, = data["choices"]
            message = choice["message"]
            answer = message["content"]
            if (data.get("error") or choice.get("finish_reason") != "stop" or message.get("role") != "assistant"
                    or message.get("refusal") or message.get("tool_calls") or message.get("function_call")
                    or not isinstance(answer, str) or not answer.strip() or len(answer) > 8192):
                return
        except (TypeError, AttributeError, KeyError, ValueError, RecursionError):
            return
        key = (lookup.scope, lookup.vector)
        if key in self.entries:
            self.entries.pop(key)[2].cancel()
        if len(self.entries) >= self.capacity:
            self.entries.popitem(last=False)[1][2].cancel()
        timer = asyncio.get_running_loop().call_later(self.ttl, self.entries.pop, key, None)
        self.entries[key] = (time.monotonic() + self.ttl, answer, timer)

    def clear(self):
        self.generation += 1
        for _, _, timer in self.entries.values():
            timer.cancel()
        self.entries.clear()


def cached_response(model, answer):
    # Never reissue the provider's request ID, cookies, billing or usage.
    return httpx.Response(200, json={
        "id": "chatcmpl-cache-" + uuid.uuid4().hex, "object": "chat.completion",
        "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0},
    })
