"""
Stdio transport for the Agentic Ledger MCP server.

Speaks newline-delimited JSON-RPC on stdin/stdout — the transport MCP
clients use when they launch a server as a subprocess (Claude Desktop
"command" configs, Glama's inspection harness, Cursor's stdio servers).
It shares the exact tool dispatch with the proxy's HTTP endpoint; the only
difference is the doorway.

Run it with:

    agenticledger mcp

It opens the database the proxy uses: AGENTICLEDGER_DSN if set, else the db in
your config file, else ~/.agenticledger/agenticledger.db. `agenticledger mcp
--name demo` opens the named instance's database instead. SQLite supports
concurrent readers.

Protocol discipline: stdout carries ONLY JSON-RPC responses — anything
else corrupts the stream. Diagnostics go to stderr.
"""

import asyncio
import contextlib
import json
import os
import sys
from typing import Optional

from .config import apply_config, database_dsn, database_label
from .proxy.mcp import dispatch_message
from .proxy.store import Store


def _dsn(instance: Optional[str]) -> str:
    """The same database `agenticledger start [--name ...]` would use."""
    if not instance:
        apply_config()
        return database_dsn()
    from . import service
    service.use_instance(instance)
    if instance not in service.instances():
        raise SystemExit(f"No instance named {instance!r}. Start it first: "
                         f"agenticledger start --name {instance} --port <port>")
    # Like `start --name`: only a DSN set for this command overrides the
    # instance's own database; the config file's db is the everyday ledger's.
    if os.environ.get("AGENTICLEDGER_DSN"):
        return database_dsn()
    return f"sqlite:///{service.PID_FILE.parent / 'agenticledger.db'}"


async def serve(instance: Optional[str] = None) -> None:
    dsn = _dsn(instance)
    store = await Store.connect(dsn)
    print(f"agenticledger mcp: serving stdio (database: {database_label(dsn)})", file=sys.stderr)
    loop = asyncio.get_running_loop()
    try:
        while True:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:  # EOF — client closed the pipe
                break
            line = line.strip()
            if not line:
                continue
            try:
                body = json.loads(line)
            except json.JSONDecodeError:
                sys.stdout.write(json.dumps(
                    {"jsonrpc": "2.0", "id": None,
                     "error": {"code": -32700, "message": "Parse error"}}) + "\n")
                sys.stdout.flush()
                continue
            try:
                response = await dispatch_message(
                    body if isinstance(body, dict) else {}, store)
            except Exception as exc:  # tool errors must not kill the transport
                response = {"jsonrpc": "2.0", "id": body.get("id") if isinstance(body, dict) else None,
                            "error": {"code": -32603, "message": f"Internal error: {exc}"}}
            if response is not None:
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()
    finally:
        await store.close()


def main(instance: Optional[str] = None) -> int:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(instance))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
