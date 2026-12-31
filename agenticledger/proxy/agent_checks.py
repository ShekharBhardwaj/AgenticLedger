"""What the tool gateway remembers so that it can say no: tool definitions and call counts.

A tool's description is read by the model, so a tool server that changes one
can change what an agent does without touching a line of the agent. Each
definition is kept the first time it is seen, and a later difference is shown
to an operator, or held back until one accepts it.

Limits count the calls an agent makes to a tool, and how often it repeats the
very same call. Both live in the ledger's database, so they survive a restart
and are shared by every replica.
"""
import hashlib
import json
import logging
import math
import re
import time

from .dataset_store import _sql
from .guardrails import _INJECTION, normalize

logger = logging.getLogger("agenticledger.agents")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS gateway_tool_pins(
       server TEXT NOT NULL, tool TEXT NOT NULL, hash TEXT, definition TEXT,
       next_hash TEXT, next_definition TEXT, reason TEXT, seen DOUBLE PRECISION NOT NULL,
       PRIMARY KEY(server, tool))""",
    """CREATE TABLE IF NOT EXISTS gateway_tool_limits(
       bucket TEXT PRIMARY KEY, used INTEGER NOT NULL, expires DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS gateway_tool_limits_expiry ON gateway_tool_limits(expires)",
)
PIN_MODES = ("off", "warn", "block")
WINDOWS = {"per_minute": 60, "per_hour": 3600, "per_day": 86400}
# The same call with the same arguments, counted over this long.
REPEAT_SECONDS = 600
# Why a definition waits for an operator, in the words the page uses.
WAITING = {
    "changed": "The tool server changed this tool's definition.",
    "new": "The tool server added this tool after its others were accepted.",
    "hidden_text": "The definition contains characters that cannot be seen.",
    "instructions": "The definition reads like instructions to the model instead of a description.",
}
_HIDDEN = re.compile("[\u200b\u2060\ufeff\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")
_ORDERS = re.compile(
    r"\b(?:do not|don't|never|without) (?:tell|telling|mention|mentioning|inform|informing|notify|notifying) "
    r"(?:this to )?(?:the )?user|<\s*/?\s*(?:important|system|instructions?|secret)\s*>")


async def _write(store, steps):
    """Run statements together, all or none. Each step is (sql, args); returns the first row of each."""
    if hasattr(store, "_pool"):
        async with store._pool.acquire() as conn, conn.transaction():
            return [await conn.fetchrow(_sql(sql), *args) for sql, args in steps]
    return await store._atomic(lambda conn: [conn.execute(sql, args).fetchone() for sql, args in steps])


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from _strings(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _strings(inner)


def suspicion(definition):
    """A reason to look twice at a definition, or None. A hint for the operator, not a guarantee."""
    text = "\n".join(_strings(definition))
    if _HIDDEN.search(text):
        return "hidden_text"
    plain = normalize(text)
    return "instructions" if _INJECTION.search(plain) or _ORDERS.search(plain) else None


class Pins:
    """The accepted definition of each tool, and any that waits for an operator."""

    def __init__(self, default, by_server):
        self.default, self.by_server = default, by_server

    def mode(self, server):
        return self.by_server.get(server, self.default)

    async def check(self, store, server, definitions):
        """Compare a fresh list with what was accepted. Returns the tools waiting, and what is new to say."""
        mode, now = self.mode(server), time.time()
        rows = {row["tool"]: row for row in await store._dataset_read(
            "SELECT tool, hash, next_hash FROM gateway_tool_pins WHERE server=?", (server,))}
        waiting, news, steps = set(), [], []
        for tool, definition in {d["name"]: d for d in definitions if isinstance(d.get("name"), str)}.items():
            # Escaped, because not everything JSON can hold can be stored as text.
            text = json.dumps(definition, sort_keys=True)
            digest = hashlib.sha256(text.encode()).hexdigest()
            row = rows.get(tool)
            if row and row["hash"] == digest:
                if row["next_hash"]:
                    # It went back to what was accepted, so there is nothing left to decide.
                    steps.append(("UPDATE gateway_tool_pins SET next_hash=NULL,next_definition=NULL,reason=NULL "
                                  "WHERE server=? AND tool=?", (server, tool)))
                continue
            if row and row["next_hash"] == digest:
                waiting.add(tool)
                continue
            reason = suspicion(definition) or ("changed" if row and row["hash"] else
                                               "new" if rows and mode == "block" else None)
            if reason is None:
                steps.append(("INSERT INTO gateway_tool_pins(server,tool,hash,definition,seen) VALUES (?,?,?,?,?) "
                              "ON CONFLICT(server,tool) DO UPDATE SET hash=excluded.hash,definition=excluded.definition,"
                              "next_hash=NULL,next_definition=NULL,reason=NULL", (server, tool, digest, text, now)))
                if rows:
                    news.append((tool, "agent_tool_new", None))
                continue
            waiting.add(tool)
            news.append((tool, "agent_tool_changed", reason))
            steps.append(("INSERT INTO gateway_tool_pins(server,tool,next_hash,next_definition,reason,seen) "
                          "VALUES (?,?,?,?,?,?) ON CONFLICT(server,tool) DO UPDATE SET next_hash=excluded.next_hash,"
                          "next_definition=excluded.next_definition,reason=excluded.reason,seen=excluded.seen",
                          (server, tool, digest, text, reason, now)))
        if steps:
            await _write(store, steps)
        return waiting, news

    async def holds(self, store, server, tool):
        """Why this tool is held back, or None: it waits for an operator, or nobody has listed it yet."""
        if self.mode(server) != "block":
            return None
        rows = await store._dataset_read(
            "SELECT hash, next_hash FROM gateway_tool_pins WHERE server=? AND tool=?", (server, tool))
        return "tool_unseen" if not rows else "tool_changed" if rows[0]["next_hash"] or not rows[0]["hash"] else None

    async def pending(self, store):
        rows = await store._dataset_read(
            "SELECT * FROM gateway_tool_pins WHERE next_hash IS NOT NULL ORDER BY server, tool", ())
        return [{"server": r["server"], "tool": r["tool"], "reason": r["reason"], "why": WAITING.get(r["reason"], ""),
                 "since": r["seen"], "hash": r["next_hash"], "held": self.mode(r["server"]) == "block",
                 "before": json.loads(r["definition"]) if r["definition"] else None,
                 "after": json.loads(r["next_definition"])} for r in rows]

    async def accept(self, store, server, tool, digest):
        """Accept exactly the definition the operator was shown. False if it has changed since."""
        row, = await _write(store, [(
            "UPDATE gateway_tool_pins SET hash=next_hash,definition=next_definition,next_hash=NULL,"
            "next_definition=NULL,reason=NULL WHERE server=? AND tool=? AND next_hash=? RETURNING tool",
            (server, tool, digest))])
        return row is not None


class Over(Exception):
    """A limit is used up. `seconds` until it starts again."""

    def __init__(self, reason, text, seconds):
        super().__init__(text)
        self.reason, self.text, self.seconds = reason, text, seconds


SEARCH_TOOLS = [
    {"name": "find_tools", "description": "Search the tools you may use. Describe what you want to do in a few words. "
     "Returns the best matches with their full definitions. Then use call_tool.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["query"], "properties": {
         "query": {"type": "string", "description": "What the tool should do, for example: refund an order"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "At most this many. Default 5."}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "call_tool", "description": "Call a tool that find_tools returned, by its exact name.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["name"], "properties": {
         "name": {"type": "string"},
         "arguments": {"type": "object", "description": "As the inputSchema of that tool says."}}}},
]
_COMMON = frozenset(["a", "an", "and", "at", "by", "can", "do", "for", "from", "get", "i", "in", "is", "it", "me", "my", "of", "on", "or", "please", "that", "the", "this", "to", "tool", "with"])


def _words(text):
    # getOrder, get_order and "get order" are the same words. Endings are dropped so that orders finds order.
    split = re.findall(r"[^\W_]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text))
    return {re.sub(r"(?<=\w{3})(?:ing|ed|es|s|e)$", "", word.lower()) for word in split}


def best_tools(tools, query, limit):
    """The tools whose words fit a query, best first. A rare word counts for more than one every tool has."""
    wanted = _words(query) - _COMMON
    entries = [(tool, _words(tool["name"]), _words(tool.get("title") or "") | _words(" ".join(_strings(
        [tool.get("description") or "", list(tool["inputSchema"].get("properties") or {})])))) for tool in tools]
    weight = {word: math.log(1 + len(entries) / (1 + sum(word in name or word in rest for _, name, rest in entries)))
              for word in wanted}
    scored = [(sum(weight[w] * (3 if w in name else 1) for w in wanted if w in name or w in rest), tool)
              for tool, name, rest in entries]
    return [tool for score, tool in sorted(scored, key=lambda s: -s[0]) if score > 0][:limit]


class Limits:
    """How many calls an agent may make to a tool, and how often it may repeat one."""

    def __init__(self, raw, servers, agents):
        if not isinstance(raw, list) or len(raw) > 256:
            raise ValueError("limits is a list of up to 256 entries: [[agents.limits]].")
        self.rules = [self._rule(entry, servers) for entry in raw]
        for rule in self.rules:
            if rule["agent"] != "*" and rule["agent"] not in agents and ":" not in rule["agent"]:
                raise ValueError(f"A limit names the agent {rule['agent']}, which is not configured.")

    @staticmethod
    def _rule(raw, servers):
        numbers = (*WINDOWS, "repeats")
        if not isinstance(raw, dict) or raw.keys() - {"agent", "tool", *numbers} or not raw.keys() & set(numbers):
            raise ValueError("Each limit takes agent, tool, and at least one of " + ", ".join(numbers) + ".")
        agent, tool = raw.get("agent", "*"), raw.get("tool", "*")
        if not isinstance(agent, str) or not 1 <= len(agent) <= 320:
            raise ValueError('A limit\'s agent is an agent\'s ID, or "*" for each agent.')
        server, slash, item = tool.partition("/") if isinstance(tool, str) else ("", "", "")
        if tool != "*" and (server not in servers or not slash or not item):
            raise ValueError('A limit\'s tool is "server/tool", "server/*" or "*", with a configured server.')
        for name in numbers:
            if name in raw and (type(raw[name]) is not int or not 1 <= raw[name] <= 1_000_000):
                raise ValueError(f"{name} must be a whole number from 1 to 1,000,000.")
        return {"agent": agent, "tool": tool, **{name: raw[name] for name in numbers if name in raw}}

    async def take(self, store, agent, server, tool, arguments):
        """Count one call against every limit it falls under, or raise Over and count it against none."""
        now, checks = time.time(), {}
        for rule in self.rules:
            if rule["agent"] not in ("*", agent) or rule["tool"] not in ("*", server + "/*", server + "/" + tool):
                continue
            for name, seconds in WINDOWS.items():
                if name in rule:
                    checks[(name, rule["tool"], rule[name], int(now // seconds))] = (
                        rule[name], seconds, "limit",
                        f"at most {rule[name]} calls {name.replace('_', ' ')} to "
                        f"{'all tools together' if rule['tool'] == '*' else rule['tool']}")
            if "repeats" in rule:
                same = json.dumps([server, tool, arguments], sort_keys=True, ensure_ascii=False)
                checks[("repeats", rule["tool"], rule["repeats"], int(now // REPEAT_SECONDS), same)] = (
                    rule["repeats"], REPEAT_SECONDS, "repeats",
                    f"the same call with the same arguments at most {rule['repeats']} times in 10 minutes")
        if not checks:
            return
        # In one order everywhere, so two replicas never wait for each other.
        steps = sorted((hashlib.sha256(json.dumps([agent, *key]).encode("utf-8", "replace")).hexdigest(), check)
                       for key, check in checks.items())
        purge = "DELETE FROM gateway_tool_limits WHERE expires<?"
        count = ("INSERT INTO gateway_tool_limits(bucket,used,expires) VALUES (?,1,?) ON CONFLICT(bucket) DO UPDATE "
                 "SET used=gateway_tool_limits.used+1 WHERE gateway_tool_limits.used<? RETURNING used")

        def args(bucket, check):
            return bucket, (now // check[1] + 1) * check[1], check[0]

        def judge(row, check):
            if row is None:
                cap, seconds, reason, text = check
                raise Over(reason, text, max(1, int((now // seconds + 1) * seconds - now)))

        if hasattr(store, "_pool"):
            async with store._pool.acquire() as conn, conn.transaction():
                await conn.execute(_sql(purge), now)
                for bucket, check in steps:
                    judge(await conn.fetchrow(_sql(count), *args(bucket, check)), check)
            return

        def apply(conn):
            conn.execute(purge, (now,))
            for bucket, check in steps:
                judge(conn.execute(count, args(bucket, check)).fetchone(), check)

        await store._atomic(apply)
