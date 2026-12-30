"""One address, two kinds of tools, and everything the ledger does around them.

    python examples/tool-gateway/try_it.py

Starts a ledger of its own on a free port with a temporary database, a small
tool program and a small web API, and acts as an agent in front of them. Needs
no provider key, reaches nothing outside this machine and leaves nothing behind.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADMIN = {"x-agenticledger-api-key": "example-admin-key"}


class Orders(BaseHTTPRequestHandler):
    """The web API. It knows nothing about agents or MCP."""

    def do_GET(self):
        body = json.dumps({"id": int(self.path.rsplit("/", 1)[1]), "status": "shipped"}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def free_port():
    with ThreadingHTTPServer(("127.0.0.1", 0), Orders) as server:
        return server.server_address[1]


def http(url, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"content-type": "application/json",
                                                 "accept": "application/json, text/event-stream", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


class Ledger:
    def __init__(self, folder, orders_port, notes_version="1"):
        self.url = f"http://127.0.0.1:{free_port()}"
        agents = {
            "preview_only": False, "pin_tools": "block",
            "servers": {
                "notes": {"command": [sys.executable, str(HERE / "notes_server.py")],
                          "env": {"NOTES_VERSION": notes_version}},
                "orders": {"url": f"http://127.0.0.1:{orders_port}", "local": True,
                           "openapi": str(HERE / "orders.json")}},
            "identities": {"assistant": {"tools": ["notes/read", "orders/getOrder"]}},
            "limits": [{"tool": "orders/*", "repeats": 3}]}
        env = {"PATH": os.environ["PATH"], "HOME": folder, "AGENTICLEDGER_HOST": "127.0.0.1",
               "AGENTICLEDGER_PORT": self.url.rsplit(":", 1)[1], "AGENTICLEDGER_DSN": f"sqlite:///{folder}/ledger.db",
               "AGENTICLEDGER_API_KEY": ADMIN["x-agenticledger-api-key"], "AGENTICLEDGER_AGENTS": json.dumps(agents),
               "AGENTICLEDGER_GUARDRAILS": json.dumps({"mode": "enforce"})}
        self.log = open(f"{folder}/ledger.log", "w")  # noqa: SIM115 - closed in __exit__
        self.process = subprocess.Popen([sys.executable, "-m", "agenticledger.proxy"], cwd=HERE.parents[1], env=env,
                                        stdout=self.log, stderr=self.log)

    def __enter__(self):
        for _ in range(150):
            try:
                if http(self.url + "/health")[0] == 200:
                    return self
            except OSError:
                time.sleep(0.1)
        raise SystemExit(f"The ledger did not start. See {self.log.name}")

    def __exit__(self, *_):
        self.process.terminate()
        self.process.wait(10)
        self.log.close()

    def agent(self):
        _, card = http(self.url + "/api/agents/assistant/credentials", {"hours": 1}, ADMIN)
        headers = {"authorization": "Bearer " + card["token"], "x-agenticledger-session-id": "example"}

        def ask(method, params=None, **more):
            _, answer = http(self.url + "/agents/mcp", {"jsonrpc": "2.0", "id": 1, "method": method,
                                                        "params": params or {}}, {**headers, **more})
            return answer.get("result") or answer
        return ask


def text(answer):
    return answer["content"][0]["text"] if "content" in answer else answer["error"]["message"]


def check(claim, held, shown):
    print(f"{'ok ' if held else 'NOT'}  {claim}\n       {shown}")
    if not held:
        raise SystemExit(1)


def main():
    orders = ThreadingHTTPServer(("127.0.0.1", 0), Orders)
    threading.Thread(target=orders.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as folder:
        with Ledger(folder, orders.server_address[1]) as ledger:
            ask = ledger.agent()
            names = sorted(t["name"] for t in ask("tools/list")["tools"])
            check("One address lists the tools of a program and of a web API, and only the allowed ones.",
                  names == ["notes__read", "orders__getOrder"], names)
            order = text(ask("tools/call", {"name": "orders__getOrder", "arguments": {"id": 7332}}))
            check("The web API answers as a tool.", "shipped" in order, order)
            wrong = text(ask("tools/call", {"name": "orders__getOrder", "arguments": {"order": 1}}))
            check("Arguments that do not fit are refused before anything is sent.", "Unknown argument" in wrong, wrong)
            note = text(ask("tools/call", {"name": "notes__read", "arguments": {"name": "deploy"}}))
            check("A key in a tool's answer does not reach the model.", "not-a-real-key" not in note, note)
            for _ in range(3):
                last = text(ask("tools/call", {"name": "orders__getOrder", "arguments": {"id": 7332}}))
            check("An agent stuck on one call is stopped.", "shipped" not in last, last)
            again = ask("tools/call", {"name": "orders__getOrder", "arguments": {"id": 7332}},
                        **{"x-agenticledger-rehearse": "example"})
            check("A rehearsal answers from the record. The API is not called.", "shipped" in text(again), text(again))
            _, found = http(ledger.url + "/api/gateway-calls?q=7332", headers=ADMIN)
            check("Every call can be found by what was in it.", len(found) >= 4,
                  ", ".join(f"{r['server']}/{r['tool']} {r['outcome']}" for r in found))
        with Ledger(folder, orders.server_address[1], notes_version="2") as ledger:
            ask = ledger.agent()
            names = [t["name"] for t in ask("tools/list")["tools"]]
            _, registry = http(ledger.url + "/api/agents", headers=ADMIN)
            change, = registry["tool_changes"]
            check("The notes tool changed its description overnight, so it is held back.",
                  names == ["orders__getOrder"], f"{change['server']}/{change['tool']}: {change['after']['description']}")
    orders.shutdown()


if __name__ == "__main__":
    main()
