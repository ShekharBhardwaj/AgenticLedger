"""Turn the MCP servers someone already has into [agents] settings.

Reads the files coding agents keep (mcpServers, or VS Code's servers) and
prints TOML. Nothing is written, no secret is printed, and nothing is started
unless asked for with --discover.
"""
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .proxy.redact import _BUILTIN_PATTERNS

_SECRET_NAME = re.compile(r"key|token|secret|pass|pwd|credential|auth|cookie|header|dsn|ur[il]|conn|\bpat\b|_pat$", re.I)
# A setting nobody would mind reading. Every other value goes behind a variable.
_PLAIN = re.compile(r"(?:true|false|\d{1,6}|[a-z]{2,12})")
_KEY = re.compile(_BUILTIN_PATTERNS["api_key"])
_VARIABLE = re.compile(r"\$\{?(?:env:)?([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}?")
PLACES = (".mcp.json", ".cursor/mcp.json", ".vscode/mcp.json", "~/.claude.json", "~/.cursor/mcp.json",
          "~/Library/Application Support/Claude/claude_desktop_config.json")


def _opaque(text):
    """Looks like a key and not like a word: long, and a mix no name has."""
    return any((re.search(r"\d", part) and re.search(r"[a-z]", part) and re.search(r"[A-Z]", part))
               or re.fullmatch(r"[0-9a-fA-F-]{24,}", part)
               for part in re.findall(r"[A-Za-z0-9_-]{16,}", text))


def _telling(arguments):
    """Whether a program's arguments carry something that must not be printed."""
    before = ""
    for part in arguments:
        if (_KEY.search(part) or re.search(r"bearer|authorization|://[^/\s]*@", part, re.I) or _opaque(part)
                or (_SECRET_NAME.search(part.partition("=")[0]) and "=" in part)
                or (before.startswith("-") and (_SECRET_NAME.search(before) or before == "-H")
                    and not part.startswith("-") and not re.fullmatch(r"https?://[\w.:/-]*", part))):
            return True
        before = part
    return False


class Found:
    def __init__(self):
        self.servers, self.skipped = {}, []
        # Each variable to set: where its value is today, and apart from that, the value itself.
        self.variables, self.values = {}, {}

    def name(self, raw):
        base = re.sub(r"[^a-z0-9_-]+", "-", str(raw).lower()).strip("-_") or "server"
        base = (base if base[0].isalpha() else "s-" + base)[:60]
        name, count = base, 2
        while name in self.servers:
            name, count = f"{base}-{count}", count + 1
        return name

    def secret(self, server, label, value):
        """The variable that will hold a secret. The value is kept only for --discover, never shown."""
        base = name = "AGENTICLEDGER_AGENT_SECRET_" + re.sub(
            r"[^A-Z0-9]+", "_", f"{server}_{label}".upper()).strip("_")
        count = 2
        while name in self.variables:         # two names that differ only in punctuation are two secrets
            name, count = f"{base}_{count}", count + 1
        whole = _VARIABLE.fullmatch(value)
        self.variables[name] = whole[1] if whole else None
        self.values[name] = os.environ.get(whole[1]) if whole else value
        return name

    def program(self, raw_name, command, arguments, env):
        if _telling([str(command), *map(str, arguments or [])]):
            self.skipped.append(f"{raw_name}: an argument looks like a secret. Move it to env, then import again.")
            return
        name, entry = self.name(raw_name), {"command": [str(command), *map(str, arguments or [])]}
        table = {}
        for key, value in (env or {}).items():
            value = str(value)
            plain = _PLAIN.fullmatch(value) and not _SECRET_NAME.search(key)
            table[key] = value if plain else "$" + self.secret(name, key, value)
        if table:
            entry["env"] = table
        self.servers[name] = entry

    def address(self, raw_name, url, headers=None, **more):
        parts = urlsplit(str(url))
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment
                or "@" in parts.netloc or _opaque(parts.path) or _KEY.search(parts.path)):
            self.skipped.append(f"{raw_name}: its address has a part the ledger does not print or keep (a query, a "
                                "user name, a key in its path, or no http scheme). Add this server by hand.")
            return
        name, entry = self.name(raw_name), {"url": str(url), **more}
        if parts.scheme == "http":
            entry["local"] = True
        # The header that is the key comes first, whatever order the file has.
        for header, value in sorted((headers or {}).items(), key=lambda h: (
                h[0].lower() != "authorization", not _SECRET_NAME.search(h[0]))):
            if "key_env" in entry:
                self.skipped.append(f"{raw_name}: only one header can carry a key. {header} was left out.")
                continue
            value = str(value)
            if header.lower() == "authorization":
                if not value.lower().startswith("bearer "):
                    self.skipped.append(f"{raw_name}: its Authorization header is not a bearer key. It was left out.")
                    continue
                entry["key_env"] = self.secret(name, "key", value[7:].strip())
            else:
                entry.update(key_env=self.secret(name, "key", value), key_header=header)
        self.servers[name] = entry


def _client_file(data, found):
    groups = [data.get("mcpServers"), data.get("servers")]
    # Claude Code keeps servers for each project folder beside the ones for every folder.
    groups += [p.get("mcpServers") for p in (data.get("projects") or {}).values() if isinstance(p, dict)] if isinstance(
        data.get("projects"), dict) else []
    for group in groups:
        for name, entry in (group if isinstance(group, dict) else {}).items():
            if not isinstance(entry, dict):
                continue
            if entry.get("command"):
                found.program(name, entry["command"], entry.get("args"), entry.get("env"))
            elif entry.get("type") == "sse":
                found.skipped.append(f"{name}: it uses the old SSE transport. Point it at the server's /mcp address.")
            elif entry.get("url"):
                found.address(name, entry["url"], entry.get("headers"))


def read(path):
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError:
        try:
            # VS Code allows comments and a comma after the last entry.
            data = json.loads(re.sub(r',(\s*[}\]])', r"\1", re.sub(
                r'("(?:[^"\\]|\\.)*")|//[^\n]*|/\*[\s\S]*?\*/', lambda m: m[1] or "", text)))
        except ValueError as error:
            line = getattr(error, "lineno", None)
            raise ValueError("it is not valid JSON" + (f", near line {line}." if line else ".")) from None
    if not isinstance(data, dict):
        raise ValueError(f"{path} holds no settings.")
    found = Found()
    _client_file(data, found)
    return found


def _toml(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml, value)) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items()) + " }"
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


async def discover(found):
    """Start or reach each server once and ask what tools it has."""
    from .proxy.agents import AgentGateway

    async def allowed(_):
        return None

    class Every:
        def __contains__(self, _):
            return True

    tools, before = {}, {name: os.environ.get(name) for name in found.variables}
    for name, value in found.values.items():
        if value:
            os.environ[name] = value

    async def one(name, entry):
        gateway = None
        try:
            gateway = AgentGateway({"servers": {name: entry}}, True, True)
            destination = gateway.servers[name]
            carrier = gateway.carrier(name, destination, "import", allowed)
            async with carrier.client:
                await carrier.confine(gateway.resolve, gateway.networks)
                result = await asyncio.wait_for(carrier.mcp(Every(), None, {}), 60)
            tools[name] = [tool["name"] for tool in result["tools"]]
        except Exception as error:
            found.skipped.append(f"{name}: its tools could not be listed ({type(error).__name__}"
                                 f"{': ' + str(error) if isinstance(error, ValueError) else ''}). Add them by hand.")
        finally:
            if gateway:
                await gateway.close()

    await asyncio.gather(*(one(name, entry) for name, entry in found.servers.items()))
    for name, value in before.items():
        os.environ.pop(name, None)
        if value is not None:
            os.environ[name] = value
    return tools


def render(found, agent, tools):
    lines = []
    for name, entry in found.servers.items():
        lines += [f"[agents.servers.{name}]", *(f"{key} = {_toml(value)}" for key, value in entry.items()), ""]
    grants = [f"{server}/{tool}" for server in found.servers for tool in tools.get(server, [])
              if re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", tool)]
    lines.append(f"[agents.identities.{agent}]")
    if grants:
        lines += ["# Every tool these servers have today. Remove the ones this agent should not use.",
                  "tools = [", *(f"    {json.dumps(grant)}," for grant in grants), "]"]
    else:
        lines += ["# Name each tool this agent may use, as server/tool. --discover fills this in.", "tools = []"]
    return "\n".join(lines) + "\n"


def run(args) -> int:
    if args.file:
        path = Path(args.file).expanduser()
    else:
        path = next((p for p in (Path(place).expanduser() for place in PLACES) if p.is_file()), None)
        if path is None:
            print("No MCP settings found. Name the file: agenticledger agents import path/to/.mcp.json", file=sys.stderr)
            return 1
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", args.agent):
        print("The agent's ID is lowercase letters, digits, - and _, starting with a letter.", file=sys.stderr)
        return 1
    try:
        found = read(path)
    except Exception as error:
        print(f"Cannot read {path}: {error}", file=sys.stderr)
        return 1
    if not found.servers:
        print(f"No tool server in {path} can be imported.", file=sys.stderr)
    tools = asyncio.run(discover(found)) if args.discover and found.servers else {}
    if found.servers:
        print(f"# From {path}. Add this to the ledger's settings file: agenticledger config path\n")
        print(render(found, args.agent, tools), end="")
    if found.variables:
        print("\nSet these before the ledger starts. Their values are in the file you imported:", file=sys.stderr)
        for name, source in found.variables.items():
            print(f"  {name}" + (f"  (the value of {source})" if source else ""), file=sys.stderr)
    for line in found.skipped:
        print(f"Not imported or only partly: {line}", file=sys.stderr)
    return 0 if found.servers else 1
