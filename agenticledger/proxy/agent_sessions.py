"""Sessions the tool gateway keeps open with a tool server that opts in.

A browser tool keeps its browser inside its session. Close the session and
the page is gone. For a server with `sessions = true` the gateway gives the
client a session ID of its own and keeps one open session with the tool
server behind it.

A session saves no checks. Every call inside it is still decided, audited
and recorded one by one. Sessions live in this process's memory only: after
a restart they are gone and clients start again.
"""
import asyncio
import logging
import secrets
import time
from contextlib import suppress

from .agent_transport import Delivery
from .tool_record import ISSUER

logger = logging.getLogger("agenticledger.agents")

# How often open sessions are looked over for one that should end.
SWEEP_SECONDS = 5
# Every session in this process, whoever holds it. A plain safety ceiling.
TOTAL = 1024
# Why a session ended, in the words the operator's page and the audit trail use.
ENDINGS = {
    "client": "The agent closed it.",
    "idle": "It sat unused past the server's session_minutes.",
    "credential": "The credential that opened it was revoked or expired.",
    "stop": "Stop all calls was switched on.",
    "operator": "An operator closed it.",
    "lost": "The tool server had dropped its side.",
    "not_local": "The tool server's name pointed outside the allowed network ranges.",
    "shutdown": "The ledger shut down.",
}


class Full(Exception):
    """The caller, or the whole ledger, already holds as many sessions as allowed."""


class Session:
    def __init__(self, actor, server, destination, transport):
        # The ID is the client's handle and is never written anywhere. The ref is
        # what the audit trail, the record and the operator's page show instead.
        self.id, self.ref = secrets.token_urlsafe(32), secrets.token_hex(6)
        self.actor, self.server, self.idle = actor, server, destination.idle
        self.opened = self.used = time.time()
        self.calls, self.closed, self.guard = 0, False, None
        # One operation at a time: a browser does one thing at a time too.
        self.lock = asyncio.Lock()
        self.delivery = Delivery(destination, self._guard, transport)

    async def _guard(self, outbound):
        # Each call sets its own check for the time it holds the session, so
        # every request to the tool server is tied to one decided call.
        if self.guard is not None:
            await self.guard(outbound)

    def owned_by(self, actor):
        """A session belongs to one credential. A caller an identity service vouches for
        presents a fresh token as the old one runs out, so it is known by issuer and subject."""
        mine = self.actor
        if (actor.issuer, actor.entity) != (mine.issuer, mine.entity):
            return False
        return actor.issuer != ISSUER or actor.token_id == mine.token_id

    def row(self):
        return {"ref": self.ref, "agent": self.actor.entity or self.actor.name, "issuer": self.actor.issuer,
                "server": self.server,
                "opened_at": self.opened, "last_used_at": self.used, "calls": self.calls,
                "busy": self.lock.locked(), "idle_seconds": self.idle}


class Sessions:
    def __init__(self, per_agent):
        self.per_agent, self.open, self.ended = per_agent, {}, None
        self._sweeper, self._releasing = None, set()

    def start(self, actor, server, destination, transport):
        # The limit is the agent's, however many credentials it holds. A session still belongs to one.
        same = (actor.issuer, actor.entity)
        if (len(self.open) >= TOTAL
                or sum(1 for s in self.open.values() if (s.actor.issuer, s.actor.entity) == same) >= self.per_agent):
            raise Full
        session = Session(actor, server, destination, transport)
        self.open[session.id] = session
        return session

    def find(self, actor, server, session_id):
        """The caller's own open session on this server, or None. Someone else's ID finds nothing."""
        session = self.open.get(session_id) if isinstance(session_id, str) else None
        if session is None or session.server != server or not session.owned_by(actor):
            return None
        # Finding a session is not using it. Only a call sent to the tool server moves the
        # idle clock, so a ping or a refused call cannot keep a session open.
        return session

    def by_ref(self, ref):
        return next((s for s in self.open.values() if s.ref == ref), None)

    def rows(self):
        return [s.row() for s in sorted(self.open.values(), key=lambda s: s.opened)]

    def watch(self, due):
        """Start looking over open sessions. `due(session)` gives a reason to end one, or None."""
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.create_task(self._sweep(due))

    async def _sweep(self, due):
        while self.open:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                for session, reason in await due(list(self.open.values())):
                    await self.end(session, reason)
            except Exception:
                # Looking again in a few seconds is the remedy. Calls are refused by their own checks meanwhile.
                logger.warning("Tool gateway sessions could not be looked over", exc_info=True)

    async def end(self, session, reason, *, tell=True, by=None, request=None):
        """Take the session away now. Its tool server is told once any call in flight has finished."""
        if self.open.pop(session.id, None) is None:
            return
        session.closed = True
        # Letting go of the tool server's side starts first, so it happens even if whoever
        # asked for the ending goes away before the ending is written down.
        task = asyncio.create_task(self._release(session, tell))
        self._releasing.add(task)
        task.add_done_callback(self._releasing.discard)
        if self.ended:
            with suppress(Exception):
                await self.ended(session, reason, by, request)

    async def _release(self, session, tell):
        # A call in flight is never cut. It finishes within the server's own time limit.
        async with session.lock:
            session.guard = None
            if tell:
                await session.delivery.release()
            with suppress(Exception):
                await session.delivery.client.aclose()

    async def close(self):
        """Shutdown: end every session and give the tool servers a moment to hear it."""
        for session in list(self.open.values()):
            await self.end(session, "shutdown")
        if self._sweeper is not None:
            self._sweeper.cancel()
        if self._releasing:
            _, late = await asyncio.wait(self._releasing.copy(), timeout=5)
            for task in late:
                task.cancel()
