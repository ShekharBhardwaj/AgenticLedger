"""The compressor chain (docs/chaining.md): agent -> ledger -> second
proxy -> upstream. The docs claim the chain mechanics are proven by
test; this is that test. The back proxy runs as a REAL subprocess
server and the hops speak real HTTP, because two in-process ASGI test
clients share event loops in ways loop-bound database drivers reject
(the Postgres CI matrix caught exactly that).
"""

import gzip
import json
import os
import socket
import subprocess
import sys
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx2 as httpx
import pytest

from .conftest import openai_sse

pytestmark = pytest.mark.skipif(os.name != "posix", reason="subprocess server test is POSIX-only")

REPLY = {"id": "c", "object": "chat.completion", "model": "gpt-4o",
         "choices": [{"index": 0, "finish_reason": "stop",
                      "message": {"role": "assistant", "content": "through both hops"}}],
         "usage": {"prompt_tokens": 900, "completion_tokens": 30}}


class _Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        streaming = request.get("stream")
        body = openai_sse("through both hops") if streaming else json.dumps(REPLY).encode()
        encoding = self.headers.get("x-test-encoding")
        self.send_response(200)
        if encoding:
            body = {"gzip": gzip.compress, "deflate": zlib.compress}[encoding](body)
            self.send_header("content-encoding", encoding)
            self.send_header("x-test-sent-encoding", encoding)
        self.send_header("content-type", "text/event-stream" if streaming else "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def back_url(tmp_path):
    provider = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
    provider_port, back_port = provider.server_port, _free_port()
    Thread(target=provider.serve_forever, daemon=True).start()

    config = tmp_path / "config.toml"
    config.touch()
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("AGENTICLEDGER_")},
           "AGENTICLEDGER_CONFIG": str(config),
           "AGENTICLEDGER_HOST": "127.0.0.1",
           "AGENTICLEDGER_PORT": str(back_port),
           "AGENTICLEDGER_DSN": f"sqlite:///{tmp_path}/back.db",
           "AGENTICLEDGER_UPSTREAM_URL": f"http://127.0.0.1:{provider_port}"}
    back = subprocess.Popen([sys.executable, "-m", "agenticledger.proxy"],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(80):
            time.sleep(0.25)
            try:
                if httpx.get(f"http://127.0.0.1:{back_port}/health", timeout=2).status_code == 200:
                    break
            except Exception:
                continue
        else:
            pytest.fail("back proxy never came up")

        yield f"http://127.0.0.1:{back_port}"
    finally:
        back.terminate()
        back.wait(timeout=10)
        provider.shutdown()
        provider.server_close()


def test_chain_records_on_both_hops_and_keeps_attribution(proxy, back_url):
    # The FRONT ledger: the standard fixture (suite's own store backend),
    # its upstream client swapped for a REAL one aimed at the back hop.
    front = proxy(upstream_url=back_url)
    front.app.state.client = httpx.AsyncClient(base_url=back_url, timeout=httpx.Timeout(30.0))

    body = {"model": "gpt-4o",
            "messages": [{"role": "system", "content": "chain system prompt " * 40},
                         {"role": "user", "content": "prove the chain"}]}
    resp = front.post("/r/chain-proof/1/v1/chat/completions", json=body,
                      headers={"x-agenticledger-session-id": "chain-s"})
    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "through both hops"

    # Front hop: recorded, priced, run identity held.
    runs = {r["run_id"]: r for r in front.get("/api/runs").json()}
    assert "chain-proof" in runs and runs["chain-proof"]["call_count"] == 1
    rows = front.get("/session/chain-s").json()
    assert len(rows) == 1 and rows[0]["cost_usd"] and rows[0]["cost_usd"] > 0

    # Back hop: the second proxy captured the same traffic independently.
    back_rows = httpx.get(f"{back_url}/api/sessions", timeout=5).json()
    assert sum(s["call_count"] for s in back_rows) == 1


def test_decoded_provider_responses_over_http(back_url):
    """Exercise real HTTP framing on both sides of the proxy."""
    with httpx.Client(base_url=back_url, timeout=5) as client:
        for encoding in ("gzip", "deflate"):
            for streaming in (False, True):
                response = client.post(
                    "/v1/chat/completions",
                    headers={"x-test-encoding": encoding, "x-agenticledger-session-id": "decoded"},
                    json={"model": "gpt-4o", "messages": [], "stream": streaming},
                )
                assert response.status_code == 200
                assert response.headers["x-test-sent-encoding"] == encoding
                assert "content-encoding" not in response.headers
                if streaming:
                    assert "content-length" not in response.headers
                    assert response.content == openai_sse("through both hops")
                else:
                    assert int(response.headers["content-length"]) == len(response.content)
                    assert response.content == json.dumps(REPLY).encode()
        rows = client.get("/session/decoded").json()
        assert len(rows) == 4 and all(row["content"] == "through both hops" for row in rows)
