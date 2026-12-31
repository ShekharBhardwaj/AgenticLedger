"""A small real MCP server over stdin and stdout, run as a program by test_agent_stdio.py. Not a test itself."""
import json
import os
import sys
import threading
import time

notes, lock = [], threading.Lock()


def say(message):
    with lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def call(ref, name, arguments):
    if name == "note":
        notes.append(arguments["text"])
        text = " | ".join(notes)
    elif name == "pid":
        text = str(os.getpid())
    elif name == "env":
        text = json.dumps(dict(os.environ))
    elif name == "slow":
        time.sleep(arguments["seconds"])
        text = f"slept {arguments['seconds']}"
    elif name == "crash":
        print("the disk is full", file=sys.stderr, flush=True)
        os._exit(3)
    elif name == "strict":
        return say({"jsonrpc": "2.0", "id": ref, "error": {"code": -32602, "message": "city is required"}})
    say({"jsonrpc": "2.0", "id": ref, "result": {"content": [{"type": "text", "text": text}]}})


TOOLS = ("note", "pid", "env", "slow", "crash", "strict", "secret_tool")

if "broken" in sys.argv:
    print("no such module", file=sys.stderr)
    sys.exit(1)
print("Starting up, this line is not JSON", flush=True)
for line in sys.stdin:
    message = json.loads(line)
    ref, method, params = message.get("id"), message.get("method"), message.get("params", {})
    if method == "initialize":
        # Something only a full client offers. The gateway has to answer it, or this server would wait.
        say({"jsonrpc": "2.0", "id": "r1", "method": "roots/list"})
        say({"jsonrpc": "2.0", "id": ref, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                                                     "serverInfo": {"name": "notes", "version": "1"}}})
    elif method == "tools/list":
        say({"jsonrpc": "2.0", "id": ref, "result": {"tools": [
            {"name": name, "description": name, "inputSchema": {"type": "object"}} for name in TOOLS]}})
    elif method == "tools/call":
        threading.Thread(target=call, args=(ref, params["name"], params.get("arguments", {})), daemon=True).start()
