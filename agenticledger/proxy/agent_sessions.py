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

from fastapi import HTTPException

from .agent_stdio import Pipe, Process
from .agent_transport import Delivery
from .tool_record import ISSUER

logger = logging.getLogger("agenticledger.agents")

# How often open sessions are looked over for one that should end.
SWEEP_SECONDS = 5
# Every session in this process, whoever holds it. A plain safety ceiling.
TOTAL = 1024
# Connections to the shared address one agent may hold. The one unused for longest makes room for a new one.
FRONTS = 64
# Why a session ended, in the words the operator's page and the audit trail use.
ENDINGS = {
    "client": "The agent closed it.",
    "idle": "It sat unused past the server's session_minutes.",
    "credential": "The credential that opened it was revoked or expired.",
    "stop": "Stop all calls was switched on.",
    "operator": "An operator closed it.",
    "settings": "New settings changed or removed its tool server or its agent.",
    "lost": "The tool server had dropped its side.",
    "not_local": "The tool server's name pointed outside the allowed network ranges.",
    "replaced": "The agent opened more connections than it may hold, and this was the oldest.",
    "shutdown": "The ledger shut down.",
}


class Full(Exception):
    """The caller, or the whole ledger, already holds as many sessions as allowed."""


class Owned:
    """Something one credential opened, and only that credential may use."""

    def owned_by(self, actor):
        """A caller an identity service vouches for presents a fresh token as the
        old one runs out, so it is known by issuer and subject."""
        mine = self.actor
        if (actor.issuer, actor.entity) != (mine.issuer, mine.entity):
            return False
        return actor.issuer != ISSUER or actor.token_id == mine.token_id


# How long a shutdown waits for calls that are still running, in seconds.
PATIENCE = 5


class Front(Owned):
    """A caller's connection to the address that serves every server.

    It holds nothing with a tool server until a call needs it. Then it keeps one
    session with each server that has them, and those are ordinary sessions:
    listed, limited, audited and ended like any other.
    """

    def __init__(self, actor):
        self.id, self.actor, self.inner = secrets.token_urlsafe(32), actor, {}
        self.lock, self.used, self.closed = asyncio.Lock(), time.monotonic(), False

    async def opened(self, server, start):
        """The session with one server, opened by whichever of several calls gets here first."""
        async with self.lock:
            if self.closed:
                raise HTTPException(404, "The session has ended. Start a new one.")
            if server not in self.inner:
                self.inner[server] = await start()
            return self.inner[server]


class Session(Owned):
    def __init__(self, actor, server, destination, transport):
        # The ID is the client's handle and is never written anywhere. The ref is
        # what the audit trail, the record and the operator's page show instead.
        self.id, self.ref = secrets.token_urlsafe(32), secrets.token_hex(6)
        self.actor, self.server, self.idle = actor, server, destination.idle
        self.delivery_to = destination
        self.opened = self.used = time.time()
        self.calls, self.closed, self.guard = 0, False, None
        # One operation at a time: a browser does one thing at a time too.
        self.lock = asyncio.Lock()
        self.delivery = (Pipe(Process(destination, server), self._guard, owned=True) if destination.command
                         else Delivery(destination, self._guard, transport))

    async def _guard(self, outbound):
        # Each call sets its own check for the time it holds the session, so
        # every request to the tool server is tied to one decided call.
        if self.guard is not None:
            await self.guard(outbound)

    def row(self):
        return {"ref": self.ref, "agent": self.actor.entity or self.actor.name, "issuer": self.actor.issuer,
                "server": self.server,
                "opened_at": self.opened, "last_used_at": self.used, "calls": self.calls,
                "busy": self.lock.locked(), "idle_seconds": self.idle}


class Sessions:
    def __init__(self, per_agent):
        self.per_agent, self.open, self.ended = per_agent, {}, None
        self.fronts = {}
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

    async def start_front(self, actor):
        same = (actor.issuer, actor.entity)
        mine = [f for f in self.fronts.values() if (f.actor.issuer, f.actor.entity) == same]
        crowd = mine if len(mine) >= FRONTS else list(self.fronts.values()) if len(self.fronts) >= TOTAL else None
        if crowd:
            await self.end_front(min(crowd, key=lambda f: f.used), "replaced")
        front = Front(actor)
        self.fronts[front.id] = front
        return front

    def front(self, actor, front_id):
        front = self.fronts.get(front_id) if isinstance(front_id, str) else None
        if front is None or not front.owned_by(actor):
            return None
        front.used = time.monotonic()
        return front

    async def end_front(self, front, reason, request=None):
        self.fronts.pop(front.id, None)
        async with front.lock:
            front.closed = True
            for session in list(front.inner.values()):
                await self.end(session, reason, request=request)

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
        task.session = session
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
            _, late = await asyncio.wait(self._releasing.copy(), timeout=PATIENCE)
            for task in late:
                task.cancel()
                if isinstance(task.session.delivery, Pipe):
                    task.session.delivery.process.kill()    # it must not outlive the ledger
