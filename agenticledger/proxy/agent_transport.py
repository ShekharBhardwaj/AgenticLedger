"""Outbound MCP sessions and direct HTTPS agent handoffs."""
import asyncio
import ipaddress
import json
import re
import socket
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx2 as httpx

from .auth import secret_env

VERSION = "2025-06-18"
# Versions whose session, tool, resource and prompt messages this gateway speaks.
# It proposes VERSION and accepts whichever of these the other side answers with.
VERSIONS = (VERSION, "2025-11-25", "2025-03-26", "2024-11-05")
MAX_RESPONSE = 2 * 1024 * 1024


DEFAULT_TIMEOUT = 30
DEFAULT_SESSION_MINUTES = 15
# Where a destination marked local may point by default: loopback, the three
# private IPv4 ranges and IPv6 unique local addresses. An operator adds the
# ranges their own network uses with [agents] local_networks.
DEFAULT_LOCAL_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7"))
# Never local, whatever is configured: cloud metadata services live here.
_LINK_LOCAL = (ipaddress.ip_network("169.254.0.0/16"), ipaddress.ip_network("fe80::/10"))
_RESERVED_HEADERS = {"host", "content-length", "content-type", "transfer-encoding", "connection", "accept", "cookie",
                     "mcp-session-id", "mcp-protocol-version"}
_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"{_LABEL}(\.{_LABEL})*")


def local_networks(raw):
    """The default ranges plus the operator's own, from [agents] local_networks."""
    if not isinstance(raw, list) or len(raw) > 32 or not all(isinstance(value, str) for value in raw):
        raise ValueError("local_networks must be a list of up to 32 network ranges such as \"100.64.0.0/10\".")
    extra = []
    for value in raw:
        try:
            network = ipaddress.ip_network(value, strict=True)
        except ValueError:
            raise ValueError(f"local_networks: {value!r} is not a network range such as \"100.64.0.0/10\".") from None
        # A range this wide is not a description of a private network.
        if network.prefixlen < (8 if network.version == 4 else 16):
            raise ValueError(f"local_networks: {value!r} is too wide. Use /8 or narrower for IPv4, /16 for IPv6.")
        if any(network.overlaps(blocked) for blocked in _LINK_LOCAL if blocked.version == network.version):
            raise ValueError(f"local_networks: {value!r} includes link-local addresses, which are never local.")
        extra.append(network)
    return (*DEFAULT_LOCAL_NETWORKS, *extra)


_WRITABLE = re.compile("[^\x00-\x1f\x7f\ud800-\udfff]{1,256}")


def _sendable(value):
    try:
        return bool(json.dumps(value, ensure_ascii=False).encode())
    except (ValueError, RecursionError):
        return False    # half a character, which no client could be sent


class DeliveryError(Exception):
    """No upstream error text or credentials are returned to a caller."""


class Rejected(DeliveryError):
    """The tool server answered that the call's arguments are not valid. It did not run.

    Its message is kept, cut short, so the agent can correct the call.
    """

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class SessionLost(DeliveryError):
    """The tool server answered that it no longer has the session. The call did not run."""


class Withheld(DeliveryError):
    """The tool server answered, and a guardrail keeps the answer from the agent."""


class NotLocal(DeliveryError):
    """A destination marked local resolved to an address outside this machine or its private network."""


def local_address(text, networks=DEFAULT_LOCAL_NETWORKS):
    """True for an address, written as a literal, inside the allowed ranges."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    if any(address in blocked for blocked in _LINK_LOCAL if blocked.version == address.version):
        return False
    return any(address in network for network in networks if network.version == address.version)


def _literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def resolve(host, port):
    """Every address the name resolves to, as text."""
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [entry[4][0] for entry in found]


@dataclass(frozen=True)
class Destination:
    url: str
    key: str | None = field(repr=False)
    local: bool = False
    timeout: float = DEFAULT_TIMEOUT
    sessions: bool = False
    idle: float = DEFAULT_SESSION_MINUTES * 60   # seconds a kept session may sit unused
    header: str | None = None    # the header the key travels in, when it is not a bearer credential
    command: tuple = ()          # a tool server the gateway starts itself and speaks to over stdin and stdout
    env: tuple = field(default=(), repr=False)
    cwd: str | None = None
    api: object = field(default=None, repr=False, compare=False)   # an HTTP API described by an OpenAPI file

    @property
    def transport(self):
        return "command" if self.command else "openapi" if self.api else "http"

    @property
    def encrypted(self):
        return self.url.startswith("https://")

    @classmethod
    def parse(cls, raw, *, inbox=False, networks=DEFAULT_LOCAL_NETWORKS, server=False):
        # Only a tool server can keep sessions. An inbox takes one message at a time.
        known = {"url", "key_env", "local", "timeout_seconds"} | (
            {"sessions", "session_minutes", "key_header", "openapi"} if server else set())
        if server and isinstance(raw, dict) and "command" in raw:
            return cls._started(raw)
        if not isinstance(raw, dict) or raw.keys() - known:
            raise ValueError("Expected a configured URL and optional key_env, local and timeout_seconds"
                             + (", sessions and session_minutes." if server else "."))
        sessions = raw.get("sessions", False)
        if type(sessions) is not bool:
            raise ValueError("sessions must be true or false.")
        minutes = raw.get("session_minutes", DEFAULT_SESSION_MINUTES)
        if type(minutes) not in (int, float) or not 1 <= minutes <= 1440 or ("session_minutes" in raw and not sessions):
            raise ValueError("session_minutes must be a number from 1 to 1440, on a server with sessions = true.")
        url = raw.get("url")
        if not isinstance(url, str) or not url.isascii() or not url.isprintable() or "\\" in url:
            raise ValueError("Invalid agent endpoint.")
        local = raw.get("local", False)
        if type(local) is not bool:
            raise ValueError("local must be true or false.")
        timeout = raw.get("timeout_seconds", DEFAULT_TIMEOUT)
        if type(timeout) not in (int, float) or not 1 <= timeout <= 600:
            raise ValueError("timeout_seconds must be a number from 1 to 600.")
        parts = urlsplit(url)
        if (not parts.hostname or parts.username is not None or parts.password is not None
                or parts.fragment or parts.query or parts.scheme not in ("https", "http") or parts.port == 0):
            raise ValueError("Agent destinations require fixed URLs without credentials, queries or fragments.")
        if parts.scheme == "http" and not local:
            raise ValueError("Agent destinations require HTTPS. Plain http is only for a server on this machine "
                             "or its private network: add local = true to that entry.")
        if local:
            # An address is judged now. A name is judged at each call, by where it
            # points then: a container name, a cluster service name or localhost.
            host = parts.hostname
            named = len(host) <= 253 and _HOSTNAME.fullmatch(host)
            if not (local_address(host, networks) if _literal(host) else named):
                raise ValueError("A local destination needs a host name, or an address that is loopback, "
                                 "private or inside [agents] local_networks.")
        key = None
        if "key_env" in raw or inbox:
            name = raw.get("key_env")
            if not isinstance(name, str) or not re.fullmatch(r"AGENTICLEDGER_AGENT_SECRET_[A-Z0-9_]+", name):
                raise ValueError("Use a dedicated AGENTICLEDGER_AGENT_SECRET_ variable for this endpoint.")
            key = secret_env(name)
            if not key or not key.isascii() or not key.isprintable() or key.strip() != key:
                raise ValueError(f"{name} is not set, or its value is not usable. It holds the credential "
                                 "the ledger presents to this endpoint.")
        header = raw.get("key_header")
        if header is not None and (key is None or not isinstance(header, str)
                                   or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", header)
                                   or header.lower() in _RESERVED_HEADERS):
            raise ValueError('key_header names the header that carries the key, such as "X-Api-Key", '
                             "and needs a key_env.")
        api = None
        if "openapi" in raw:
            if sessions:
                raise ValueError("An OpenAPI server has no sessions to keep.")
            from .agent_openapi import load
            api = load(raw["openapi"])
        return cls(url, key, local, timeout, sessions, minutes * 60, header, api=api)

    @classmethod
    def _started(cls, raw):
        """A tool server the ledger starts as a program on its own machine."""
        if raw.keys() - {"command", "env", "cwd", "timeout_seconds", "sessions", "session_minutes"}:
            raise ValueError("A tool server with a command takes env, cwd, timeout_seconds, sessions and "
                             "session_minutes. It has no url and no key_env: put its key in env.")
        command = raw["command"]
        if (not isinstance(command, list) or not 1 <= len(command) <= 64
                or not all(isinstance(v, str) and v and "\0" not in v and len(v) <= 4096 for v in command)):
            raise ValueError('command is a list: the program, then its arguments, such as ["npx", "-y", "some-server"].')
        env = raw.get("env", {})
        if (not isinstance(env, dict) or len(env) > 64
                or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", k) and isinstance(v, str) and "\0" not in v
                           for k, v in env.items())):
            raise ValueError("env is a table of names and text values.")
        found = []
        for name, value in env.items():
            if value.startswith("$"):
                source = value[1:]
                if not re.fullmatch(r"AGENTICLEDGER_AGENT_SECRET_[A-Z0-9_]+", source):
                    raise ValueError(f"env {name}: a value that starts with $ names a dedicated "
                                     "AGENTICLEDGER_AGENT_SECRET_ variable.")
                value = secret_env(source)
                if not value:
                    raise ValueError(f"{source} is not set. The tool server needs it as {name}.")
            found.append((name, value))
        cwd = raw.get("cwd")
        if cwd is not None and (not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir()):
            raise ValueError("cwd must be the full path of a folder that exists.")
        # The same limits as any other server, read by the same rules.
        limits = cls.parse({"url": "http://localhost", "local": True, **{
            k: raw[k] for k in ("timeout_seconds", "sessions", "session_minutes") if k in raw}}, server=True)
        return cls("", None, True, limits.timeout, limits.sessions, limits.idle,
                   command=tuple(command), env=tuple(found), cwd=cwd)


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


class Shared(httpx.AsyncBaseTransport):
    """Connections to one destination, kept open between calls so that each call does not
    greet the server again. Only the connection is shared. Headers, keys and tool server
    sessions belong to one call, and a call's client closing leaves the connections open."""

    def __init__(self):
        self.inner = httpx.AsyncHTTPTransport(trust_env=False, limits=httpx.Limits(
            max_connections=None, max_keepalive_connections=20, keepalive_expiry=30))

    async def handle_async_request(self, request):
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        """A client that ends does not end the connections. See end()."""

    async def end(self):
        await self.inner.aclose()


class _Pinned(httpx.AsyncBaseTransport):
    """Connect only to addresses that were checked, trying each in turn.

    The request keeps its name: as the Host header, and for https as the name
    the certificate is checked against. A failed connection has sent nothing,
    so moving to the next checked address repeats no work.
    """

    def __init__(self, inner, host, addresses):
        self.inner, self.host, self.addresses = inner, host, addresses

    async def handle_async_request(self, request):
        failure = None
        for address in self.addresses:
            attempt = httpx.Request(request.method, request.url.copy_with(host=address), headers=request.headers,
                                    stream=request.stream, extensions={**request.extensions, "sni_hostname": self.host})
            try:
                return await self.inner.handle_async_request(attempt)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                failure = exc
        raise failure

    async def aclose(self):
        await self.inner.aclose()


class Mcp:
    """The MCP conversation with a tool server, whatever carries the messages.

    A carrier provides post(), next_serial(), speak(), reset() and release().
    """

    # Every tool definition the last tools/list returned, before the caller's grants filter it.
    definitions: list

    async def confine(self, lookup=None, networks=None):
        """Check where a local destination points. Only an HTTP carrier has an address to check."""

    async def rpc(self, method, params):
        serial = self.next_serial()
        msg = dict(jsonrpc="2.0", id=serial, method=method, params=params)
        data = await self.post(msg, initialize=method == "initialize")
        if isinstance(data, dict) and data.get("jsonrpc") == "2.0" and "result" not in data:
            error = data.get("error")
            if type(data.get("id")) is int and data["id"] == serial and isinstance(error, dict):
                if method == "tools/call" and error.get("code") == -32602:
                    # A confirmed answer: the server read the call and refused its arguments.
                    raise Rejected(error["message"][:500] if isinstance(error.get("message"), str) else "")
                if method.endswith("/list") and error.get("code") == -32601:
                    # Also confirmed: a server without prompts, say, has none to list.
                    return {method.partition("/")[0]: []}
        if (not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or type(data.get("id")) is not int
                or data["id"] != serial or "error" in data or not isinstance(data.get("result"), dict)):
            raise DeliveryError
        return data["result"]

    async def mcp(self, allowed, tool, arguments, family="tools"):
        """One operation in a session of its own: open, do it, close."""
        try:
            await self._hello()
            return await self._operate(allowed, tool, arguments, family)
        finally:
            await self.release()

    async def within(self, allowed, tool, arguments, family="tools"):
        """One operation inside a kept session. The handshake happens once, with the first operation."""
        if not self.established:
            await self.reset()
            await self._hello()
            self.established = True
        return await self._operate(allowed, tool, arguments, family)

    async def _hello(self):
        hello = await self.rpc("initialize", {
            "protocolVersion": VERSION, "capabilities": {},
            "clientInfo": {"name": "agenticledger", "version": "1"},
        })
        if hello.get("protocolVersion") not in VERSIONS:
            raise DeliveryError
        self.speak(hello["protocolVersion"])
        await self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, reply=False)

    async def _operate(self, allowed, tool, arguments, family):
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
        params, visible, self.definitions = {}, {}, []
        key = "uri" if family == "resources" else "name"
        fields = {"tools": ("title", "inputSchema", "outputSchema", "annotations"), "resources": ("uri", "mimeType", "size"),
                  "prompts": ("arguments",)}[family]
        for _ in range(10):
            page = await self.rpc(family + "/list", params)
            if not isinstance(page.get(family), list):
                raise DeliveryError
            if family == "tools":
                # One without an input schema is never offered, and a name nobody could write down is no name.
                page[family] = [entry for entry in page[family] if isinstance(entry, dict)
                                and isinstance(entry.get("inputSchema"), dict) and isinstance(entry.get("name"), str)
                                and _WRITABLE.fullmatch(entry["name"]) and _sendable(entry)]
                self.definitions += page[family]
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


class Delivery(Mcp):
    """One isolated HTTP client per operation. No incoming headers, cookies or redirects."""

    def __init__(self, destination, guard, transport=None):
        self.destination = destination
        self.url = destination.url
        self.headers = {"Accept": "application/json, text/event-stream"}
        if destination.key:
            self.headers[destination.header or "Authorization"] = (
                destination.key if destination.header else "Bearer " + destination.key)
        self.pin = None
        if destination.local and not _literal(urlsplit(self.url).hostname):
            # Addresses are filled in by confine(), after they are checked.
            self.pin = transport = _Pinned(transport or httpx.AsyncHTTPTransport(trust_env=False),
                                           urlsplit(self.url).hostname, [])
        # The default keeps today's limits. A longer allowance also lets a slow tool answer.
        limit = destination.timeout
        wait = httpx.Timeout(limit if limit > DEFAULT_TIMEOUT else min(limit, 15), connect=min(limit, 15))
        self.client = httpx.AsyncClient(timeout=wait, trust_env=False, follow_redirects=False,
                                        transport=transport, event_hooks={"request": [guard]})
        self.serial, self.definitions = 0, []
        # True once a kept session has finished its handshake with the tool server.
        self.established = False

    async def confine(self, lookup=resolve, networks=DEFAULT_LOCAL_NETWORKS):
        """Before a call to a local destination, check where it points right now.

        Every address the name resolves to must be inside the allowed ranges, or
        nothing is sent. The connection is then made to those checked addresses
        and no others, so a second lookup cannot answer differently between the
        check and the connection.
        """
        if not self.destination.local:
            return
        parts = urlsplit(self.url)
        host = parts.hostname
        if self.pin is None:
            if not local_address(host, networks):
                raise NotLocal
            return
        try:
            found = await lookup(host, parts.port or (443 if parts.scheme == "https" else 80))
        except OSError:
            raise DeliveryError from None
        found = list(dict.fromkeys(found))
        if not found or not all(local_address(address, networks) for address in found):
            raise NotLocal
        self.pin.addresses = found

    async def post(self, body, *, reply=True, initialize=False):
        async with self.client.stream("POST", self.url, json=body, headers=self.headers) as response:
            if not response.is_success:
                # Inside a kept session, 404 is how a tool server says the session is gone.
                raise SessionLost if response.status_code == 404 and self.established else DeliveryError
            if not reply:
                return None
            if initialize and "mcp-session-id" in response.headers:
                session = response.headers["mcp-session-id"]
                if not re.fullmatch(r"[!-~]{1,512}", session):
                    raise DeliveryError
                self.headers["MCP-Session-Id"] = session
            return await _read_result(response)

    def next_serial(self):
        self.serial += 1
        return self.serial

    def speak(self, version):
        self.headers["MCP-Protocol-Version"] = version

    async def reset(self):
        # A handshake that failed part way left nothing to resume. If the tool server
        # had already begun a session, it is told to drop it before a new one starts.
        await self.release()
        self.headers.pop("MCP-Session-Id", None)
        self.headers.pop("MCP-Protocol-Version", None)

    async def release(self):
        """Tell the tool server its session is over, if it gave one.

        Release state on servers that support termination. A cleanup
        failure cannot turn a confirmed tool result into a retry.
        """
        if "MCP-Session-Id" in self.headers:
            with suppress(Exception):
                await asyncio.wait_for(self._terminate(), 1)

    async def _terminate(self):
        async with self.client.stream("DELETE", self.url, headers=self.headers):
            pass
