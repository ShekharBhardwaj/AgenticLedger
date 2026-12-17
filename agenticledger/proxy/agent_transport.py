"""Outbound MCP sessions and direct HTTPS agent handoffs."""
import asyncio
import json
import re
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx2 as httpx

from .auth import secret_env

VERSION = "2025-06-18"
MAX_RESPONSE = 2 * 1024 * 1024


class DeliveryError(Exception):
    """No upstream error text or credentials are returned to a caller."""


@dataclass(frozen=True)
class Destination:
    url: str
    key: str | None = field(repr=False)

    @classmethod
    def parse(cls, raw, *, inbox=False):
        if not isinstance(raw, dict) or raw.keys() - {"url", "key_env"}:
            raise ValueError("Expected a configured URL and optional key_env.")
        url = raw.get("url")
        if not isinstance(url, str) or not url.isascii() or not url.isprintable() or "\\" in url:
            raise ValueError("Invalid agent endpoint.")
        parts = urlsplit(url)
        if (not parts.hostname or parts.username is not None or parts.password is not None
                or parts.fragment or parts.query or parts.scheme != "https" or parts.port == 0):
            raise ValueError("Agent destinations require fixed HTTPS URLs without credentials, queries or fragments.")
        key = None
        if "key_env" in raw or inbox:
            name = raw.get("key_env")
            if not isinstance(name, str) or not re.fullmatch(r"AGENTICLEDGER_AGENT_SECRET_[A-Z0-9_]+", name):
                raise ValueError("Use a dedicated AGENTICLEDGER_AGENT_SECRET_ variable for this endpoint.")
            key = secret_env(name)
            if not key or not key.isascii() or not key.isprintable() or key.strip() != key:
                raise ValueError("Missing or invalid agent endpoint credential.")
        return cls(url, key)


async def _read_result(response):
    """Read one JSON-RPC response, stopping at its SSE event even on an open stream."""
    media = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if media not in ("application/json", "text/event-stream"):
        raise DeliveryError
    size = 0
    data = bytearray()
    lines = []
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_RESPONSE:
            raise DeliveryError
        data.extend(chunk)
        if media == "text/event-stream":
            chunks = data.split(b"\n")
            data = chunks.pop()
            for line in chunks:
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    lines.append(line[5:].lstrip(b" "))
                elif not line and lines:
                    event = json.loads(b"\n".join(lines))
                    lines.clear()
                    if not isinstance(event, dict):
                        raise DeliveryError
                    if "id" in event:
                        return event
    if media == "application/json":
        return json.loads(data)
    raise DeliveryError


class Delivery:
    """One isolated HTTP client per operation. No incoming headers, cookies or redirects."""

    def __init__(self, destination, guard, transport=None):
        self.url = destination.url
        self.headers = {"Accept": "application/json, text/event-stream"}
        if destination.key:
            self.headers["Authorization"] = "Bearer " + destination.key
        self.client = httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False,
                                        transport=transport, event_hooks={"request": [guard]})
        self.serial = 0

    async def post(self, body, *, reply=True, initialize=False):
        async with self.client.stream("POST", self.url, json=body, headers=self.headers) as response:
            if not response.is_success:
                raise DeliveryError
            if not reply:
                return None
            if initialize and "mcp-session-id" in response.headers:
                session = response.headers["mcp-session-id"]
                if not re.fullmatch(r"[!-~]{1,512}", session):
                    raise DeliveryError
                self.headers["MCP-Session-Id"] = session
            return await _read_result(response)

    async def rpc(self, method, params):
        self.serial += 1
        msg = dict(jsonrpc="2.0", id=self.serial, method=method, params=params)
        data = await self.post(msg, initialize=method == "initialize")
        if (not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or type(data.get("id")) is not int
                or data["id"] != self.serial or "error" in data or not isinstance(data.get("result"), dict)):
            raise DeliveryError
        return data["result"]

    async def mcp(self, allowed, tool, arguments, family="tools"):
        try:
            return await self._exchange(allowed, tool, arguments, family)
        finally:
            if "MCP-Session-Id" in self.headers:
                # Release state on servers that support termination. A cleanup
                # failure cannot turn a confirmed tool result into a retry.
                with suppress(Exception):
                    await asyncio.wait_for(self._terminate(), 1)

    async def _terminate(self):
        async with self.client.stream("DELETE", self.url, headers=self.headers):
            pass

    async def _exchange(self, allowed, tool, arguments, family):
        hello = await self.rpc("initialize", {
            "protocolVersion": VERSION, "capabilities": {},
            "clientInfo": {"name": "agenticledger", "version": "1"},
        })
        if hello.get("protocolVersion") != VERSION:
            raise DeliveryError
        self.headers["MCP-Protocol-Version"] = VERSION
        await self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, reply=False)
        if tool and family == "resources":
            result = await self.rpc("resources/read", {"uri": tool})
            contents = result.get("contents")
            if not isinstance(contents, list) or any(not isinstance(row, dict) or row.get("uri") != tool
                                                      for row in contents):
                raise DeliveryError
            return {"contents": contents}
        if tool and family == "prompts":
            result = await self.rpc("prompts/get", {"name": tool, "arguments": arguments})
            if not isinstance(result.get("messages"), list):
                raise DeliveryError
            return {k: result[k] for k in ("description", "messages") if k in result}
        if tool:
            result = await self.rpc("tools/call", {"name": tool, "arguments": arguments})
            if not isinstance(result.get("content"), list) or type(result.get("isError", False)) is not bool:
                raise DeliveryError
            return {k: result[k] for k in ("content", "isError", "structuredContent") if k in result}
        # Traverse a bounded number of pages internally. Upstream cursors never cross agents.
        params, visible = {}, {}
        key = "uri" if family == "resources" else "name"
        fields = {"tools": ("inputSchema", "outputSchema"), "resources": ("uri", "mimeType", "size"),
                  "prompts": ("arguments",)}[family]
        for _ in range(10):
            page = await self.rpc(family + "/list", params)
            if not isinstance(page.get(family), list):
                raise DeliveryError
            for entry in page[family]:
                if (isinstance(entry, dict) and isinstance(entry.get(key), str) and entry[key] in allowed
                        and (family != "tools" or isinstance(entry.get("inputSchema"), dict))):
                    visible[entry[key]] = {k: entry[k] for k in ("name", "description", *fields) if k in entry}
            cursor = page.get("nextCursor")
            if cursor is None:
                return {family: list(visible.values())}
            if not isinstance(cursor, str) or len(cursor) > 4096:
                raise DeliveryError
            params = {"cursor": cursor}
        raise DeliveryError
