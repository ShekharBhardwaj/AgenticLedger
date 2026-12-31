"""Tool servers the gateway starts itself and speaks to over stdin and stdout.

Most published MCP servers are programs, not addresses. Each agent gets a
process of its own, kept warm between calls, so nothing one agent does inside
a tool server is visible to another. A process starts with a short list of
harmless environment variables plus the ones its entry names: it never
inherits the ledger's own keys.
"""
import asyncio
import json
import logging
import os
import signal
import time
from collections import deque
from contextlib import suppress

from .agent_transport import MAX_RESPONSE, DeliveryError, Mcp, SessionLost

logger = logging.getLogger("agenticledger.agents")

# What a program needs to run at all. Everything else in the ledger's environment stays there.
INHERITED = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TEMP", "TMP",
             "SYSTEMROOT", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "PATHEXT", "COMSPEC")
# A warm process is let go after this long without a call.
IDLE_SECONDS = 600
# Processes for calls outside a kept session, across every agent and server.
MOST = 64
_WINDOWS = os.name == "nt"


class Process:
    """One running tool server. Calls are matched to answers by ID, so several can be in flight."""

    def __init__(self, destination, name="tool server"):
        self.destination, self.name = destination, name
        self.child, self.reader, self.chatter = None, None, None
        self.waiting, self.serial = {}, 0
        self.established, self.ended = False, False
        self.starting = asyncio.Lock()
        self.used, self.calls, self.users = time.time(), 0, 0
        self.errors = deque(maxlen=20)

    @property
    def alive(self):
        return self.child is not None and self.child.returncode is None and not self.ended

    @property
    def busy(self):
        return bool(self.users or self.waiting or self.starting.locked())

    async def start(self):
        if self.alive:
            return
        if self.ended:
            raise DeliveryError
        env = {k: os.environ[k] for k in INHERITED if k in os.environ} | dict(self.destination.env)
        try:
            self.child = await asyncio.create_subprocess_exec(
                *self.destination.command, cwd=self.destination.cwd, env=env, limit=MAX_RESPONSE,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                # A group of its own, so that ending it also ends what it started (npx starts node).
                start_new_session=not _WINDOWS)
        except (OSError, ValueError) as error:
            logger.warning("Tool server %s could not be started: %s", self.name, error)
            raise DeliveryError from None
        self.reader = asyncio.create_task(self._read())
        self.chatter = asyncio.create_task(self._listen())

    async def _read(self):
        out = self.child.stdout
        try:
            while line := await out.readline():
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    continue    # A banner or a log line on the wrong stream is not an answer.
                if not isinstance(message, dict):
                    continue
                if "method" in message:
                    if "id" in message:
                        # The server asks for something only a full client offers. Say so, or it waits for ever.
                        with suppress(OSError, DeliveryError):
                            await self.write({"jsonrpc": "2.0", "id": message["id"],
                                              "error": {"code": -32601, "message": "Not supported by this gateway"}})
                    continue
                serial = message.get("id")
                future = self.waiting.pop(serial, None) if type(serial) is int else None
                if future and not future.done():
                    future.set_result(message)
        except ValueError:
            logger.warning("Tool server %s sent a line longer than the gateway reads. It was stopped.", self.name)
        finally:
            # Nothing more will be answered. Whoever waits learns it now, not at the time limit.
            self.ended = True
            for future in self.waiting.values():
                if not future.done():
                    future.set_exception(DeliveryError())
            self.waiting.clear()
            self._signal(signal.SIGTERM)
            if self.errors:
                logger.warning("Tool server %s ended. Its last words: %s", self.name, " | ".join(self.errors)[-1000:])

    async def _listen(self):
        """Keep stderr flowing, and the last lines at hand for the ledger's own log."""
        with suppress(ValueError):
            while line := await self.child.stderr.readline():
                self.errors.append(line.decode("utf-8", "replace").rstrip()[:500])
        # A line too long to read must still not fill the pipe and stop the server.
        while await self.child.stderr.read(65536):
            pass

    async def write(self, message):
        if not self.alive:
            raise DeliveryError
        # json.dumps escapes line breaks, so one message is always one line.
        self.child.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        try:
            await self.child.stdin.drain()
        except OSError:
            raise DeliveryError from None

    async def ask(self, message):
        serial = message["id"]
        future = self.waiting[serial] = asyncio.get_running_loop().create_future()
        try:
            await self.write(message)
            return await future
        except asyncio.CancelledError:
            if message["method"] != "initialize":
                with suppress(Exception):
                    # Best effort, without waiting: the caller has already given up.
                    self.child.stdin.write(json.dumps({
                        "jsonrpc": "2.0", "method": "notifications/cancelled",
                        "params": {"requestId": serial, "reason": "The gateway's time limit was reached."},
                    }).encode() + b"\n")
            raise
        finally:
            self.waiting.pop(serial, None)

    def _signal(self, number):
        if self.child is None:
            return
        with suppress(ProcessLookupError, PermissionError):
            if _WINDOWS:
                self.child.terminate()
            else:
                os.killpg(self.child.pid, number)

    def kill(self):
        self.ended = True
        self._signal(getattr(signal, "SIGKILL", signal.SIGTERM))

    async def close(self):
        """Close its input, as MCP asks, then insist."""
        self.ended = True
        if self.child is None:
            return
        with suppress(Exception):
            self.child.stdin.close()
        for number in (None, signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
            if number is not None:
                self._signal(number)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.child.wait(), 1)
                break
        # What the program started may outlive it. The group is ended whether or not it exited by itself.
        self._signal(getattr(signal, "SIGKILL", signal.SIGTERM))
        for task in (self.reader, self.chatter):
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task


class _Use:
    """Stands where the HTTP carrier keeps its client. There is no connection to open or close, but
    while a call holds it, its program is not ended under it."""

    def __init__(self, process):
        self.process = process

    async def __aenter__(self):
        self.process.users += 1
        return self

    async def __aexit__(self, *_):
        self.process.users -= 1

    async def aclose(self):
        return None


class Pipe(Mcp):
    """One caller's use of a process. Every message it sends passes the caller's own check first."""

    def __init__(self, process, guard, *, owned=False):
        # `owned`: the process belongs to a kept session and ends with it.
        self.process, self.guard, self.owned = process, guard, owned
        self.client, self.definitions = _Use(process), []

    @property
    def established(self):
        return self.process.established

    @established.setter
    def established(self, value):
        self.process.established = value

    def next_serial(self):
        self.process.serial += 1
        return self.process.serial

    def speak(self, version):
        """Over a pipe the version is agreed once and is not repeated."""

    async def reset(self):
        """A process whose handshake failed is replaced, not reused. See Processes.take."""

    async def post(self, body, *, reply=True, initialize=False):
        await self.guard(None)
        if not reply:
            return await self.process.write(body)
        return await self.process.ask(body)

    async def within(self, allowed, tool, arguments, family="tools"):
        if self.owned and self.process.ended:
            # What the session kept went away with the process.
            raise SessionLost
        async with self.process.starting:
            await self.process.start()
            if not self.established:
                try:
                    await self._hello()
                except BaseException:
                    self.process.ended = True
                    raise
                self.established = True
        self.process.calls += 1
        try:
            return await self._operate(allowed, tool, arguments, family)
        finally:
            self.process.used = time.time()

    # Outside a session a call still uses the agent's warm process: starting one can take seconds.
    mcp = within

    async def release(self):
        if self.owned:
            await self.process.close()


class Processes:
    """The warm processes, one for each agent and server."""

    def __init__(self):
        self.held, self.closing, self.sweeper = {}, set(), None

    def take(self, server, owner, destination):
        key = (server, owner)
        process = self.held.get(key)
        if process is None or process.ended or process.destination != destination:
            if process:
                self._retire(self.held.pop(key))
            if len(self.held) >= MOST:
                # The one unused for longest makes room. One with a call in flight is never taken away.
                idle = [k for k, p in self.held.items() if not p.busy]
                if not idle:
                    raise DeliveryError
                self._close(self.held.pop(min(idle, key=lambda k: self.held[k].used)))
            process = self.held[key] = Process(destination, server)
        if self.sweeper is None or self.sweeper.done():
            self.sweeper = asyncio.create_task(self._sweep())
        process.used = time.time()
        return process

    def keep(self, servers):
        """New settings: let go of every program whose entry changed or is gone."""
        for key, process in list(self.held.items()):
            if servers.get(key[0]) != process.destination:
                self._retire(self.held.pop(key))

    def _retire(self, process):
        """End a program that takes no new calls, once the calls it already has are answered."""
        async def last():
            until = time.time() + process.destination.timeout + 5
            while not process.ended and process.busy and time.time() < until:
                await asyncio.sleep(0.05)
            await process.close()
        self._track(asyncio.create_task(last()))

    def _close(self, process):
        self._track(asyncio.create_task(process.close()))

    def _track(self, task):
        self.closing.add(task)
        task.add_done_callback(self.closing.discard)

    async def _sweep(self):
        while self.held:
            await asyncio.sleep(5)
            for key, process in list(self.held.items()):
                if process.ended or (not process.busy and time.time() - process.used > IDLE_SECONDS):
                    del self.held[key]
                    self._close(process)

    def rows(self):
        return [{"server": server, "agent": owner, "running": p.alive, "calls": p.calls, "last_used_at": p.used}
                for (server, owner), p in sorted(self.held.items())]

    async def close(self):
        if self.sweeper:
            self.sweeper.cancel()
        for process in self.held.values():
            self._close(process)
        self.held.clear()
        if self.closing:
            await asyncio.wait(self.closing.copy(), timeout=5)
