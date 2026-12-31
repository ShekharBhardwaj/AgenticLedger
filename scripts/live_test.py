"""Check the ledger against real model providers, within a spending limit.

    python scripts/live_test.py --simulate             # no keys, nothing leaves this machine
    python scripts/live_test.py --keys path/to/keys.env

The keys file has OPENAI_API_KEY=, ANTHROPIC_API_KEY= and SPENDING_LIMIT_USD=.
A provider whose key is empty is skipped. What was spent is kept beside the keys
file, so the limit holds over all runs together.

A ledger of its own runs on a free port with a temporary database. Its calls go
to a small gate in this script, which keeps what it sent (never a key), refuses a
call that could pass the limit, and sends the rest to the provider. So the checks
compare the ledger's record with what the provider was sent and what it answered.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADMIN = {"x-agenticledger-api-key": "live-test-admin"}
# Dollars for a million tokens, from the providers' own pages on 2026-12-30: up to and over the long-prompt
# threshold as (input, output, cache read, cache write). Kept apart from the ledger's table, to check it.
RATES = {
    "claude-haiku-5-5": (100_000, (0.10, 0.50, 0.01, 0.125), (0.50, 2.50, 0.05, 0.625)),
    "gpt-6-luna": (272_000, (0.10, 0.50, 0.01, 0.125), (0.20, 0.75, 0.02, 0.25)),
}
OPENAI, CLAUDE = "gpt-6-luna", "claude-haiku-5-5"
SECRET = "sk-proj-" + "Qm7Rt2Xw9Lk4Vb8Nz3Hd6Jf1" + "Ps5Gy0Ca"      # made up for this test
# The only addresses a call may go to. Nothing in a request can add one.
ADDRESSES = {
    "/v1/chat/completions": "https://api.openai.com/v1/chat/completions",
    "/v1/responses": "https://api.openai.com/v1/responses",
    "/v1/messages": "https://api.anthropic.com/v1/messages",
    "/v1/messages/count_tokens": "https://api.anthropic.com/v1/messages/count_tokens",
}


def rates(model, prompt):
    limit, short, long = RATES[model]
    return long if prompt > limit else short


def usage_of(events):
    """What the provider says it counted: (uncached input, output, cache read, cache write)."""
    seen = {}
    for event in events:
        for holder in (event, event.get("message"), event.get("response")):
            if isinstance(holder, dict) and isinstance(holder.get("usage"), dict):
                seen.update({k: v for k, v in holder["usage"].items() if v is not None})
    details = seen.get("prompt_tokens_details") or seen.get("input_tokens_details") or {}
    if "prompt_tokens" in seen or details:
        read, write = details.get("cached_tokens") or 0, details.get("cache_write_tokens") or 0
        total = seen.get("prompt_tokens", seen.get("input_tokens", 0))
        return total - read - write, seen.get("completion_tokens", seen.get("output_tokens", 0)), read, write
    if "input_tokens" not in seen:
        return None
    return (seen["input_tokens"], seen.get("output_tokens", 0), seen.get("cache_read_input_tokens") or 0,
            seen.get("cache_creation_input_tokens") or 0)


def cost_of(model, used):
    return sum(n * r for n, r in zip(used, rates(model, used[0] + used[2] + used[3]), strict=True)) / 1e6


def events_in(raw):
    """The JSON objects of an answer, whether it came whole or as a stream."""
    text = raw.decode(errors="replace")
    try:
        return [json.loads(text)]
    except ValueError:
        found = []
        for line in text.splitlines():
            if line.startswith("data:") and line[5:].strip().startswith("{"):
                found.append(json.loads(line[5:]))
        return found


class Purse:
    """What may still be spent, over every run that uses the same file."""

    def __init__(self, limit, file=None):
        self.limit, self.file, self.lock = limit, file, threading.Lock()
        self.spent = json.loads(file.read_text())["spent_usd"] if file and file.exists() else 0.0

    def hold(self, model, size, most_out):
        """Take the most this call could cost, or refuse it. A token is never shorter than one byte."""
        worst = (size * max(rates(model, size)[0], rates(model, size)[3]) + most_out * rates(model, size)[1]) / 1e6
        with self.lock:
            if self.spent + worst > self.limit:
                return None
            self._add(worst)
        return worst

    def settle(self, held, actual):
        with self.lock:
            self._add(actual - held)

    def _add(self, amount):
        self.spent += amount
        if self.file:
            self.file.write_text(json.dumps({"spent_usd": round(self.spent, 8)}))


def simulated(path, body):
    """An answer in the provider's shape that repeats the last thing it was told, stand-ins included."""
    wanted = json.dumps(body)
    held = re.search(r"AGL_[A-Z_]{1,40}_[0-9a-f]{12}", wanted)
    word = held[0] if held else "7332" if "7332" in wanted else "ok"
    tool = bool(body.get("tools")) and "tool_result" not in wanted and '"tool"' not in wanted and "function_call_output" not in wanted
    arguments = json.dumps({"command": f"deploy {word}"})
    if path.endswith("/messages"):
        block = {"type": "tool_use", "id": "toolu_1", "name": "run", "input": json.loads(arguments)} if tool else {
            "type": "text", "text": word}
        whole = {"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": [block],
                 "stop_reason": "tool_use" if tool else "end_turn", "usage": {"input_tokens": 50, "output_tokens": 9}}
        if not body.get("stream"):
            return whole
        halves = (arguments[:17], arguments[17:]) if tool else (word[:7], word[7:])
        return [{"type": "message_start", "message": {**whole, "content": [], "usage": {"input_tokens": 50, "output_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": {**block, **({"input": {}} if tool else {"text": ""})}},
                *({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": h} if tool
                   else {"type": "text_delta", "text": h}} for h in halves),
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": whole["stop_reason"]}, "usage": {"output_tokens": 9}},
                {"type": "message_stop"}]
    if path.endswith("/responses"):
        item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "run", "arguments": arguments} if tool else {
            "type": "message", "id": "m_1", "role": "assistant", "content": [{"type": "output_text", "text": word, "annotations": []}]}
        whole = {"id": "resp_1", "object": "response", "model": body["model"], "status": "completed", "output": [item],
                 "usage": {"input_tokens": 50, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 9, "total_tokens": 59}}
        if not body.get("stream"):
            return whole
        kind, value = ("response.function_call_arguments", arguments) if tool else ("response.output_text", word)
        return [{"type": kind + ".delta", "item_id": item["id"], "output_index": 0, "content_index": 0, "delta": d}
                for d in (value[:9], value[9:])] + [{"type": "response.completed", "response": whole}]
    message = {"role": "assistant", "content": None if tool else word}
    if tool:
        message["tool_calls"] = [{"id": "call_1", "type": "function", "function": {"name": "run", "arguments": arguments}}]
    whole = {"id": "c_1", "object": "chat.completion", "model": body["model"],
             "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool else "stop"}],
             "usage": {"prompt_tokens": 50, "completion_tokens": 9, "total_tokens": 59}}
    if not body.get("stream"):
        return whole
    parts = [{"tool_calls": [{"index": 0, **message["tool_calls"][0], "function": {"name": "run", "arguments": arguments[:17]}}]},
             {"tool_calls": [{"index": 0, "function": {"arguments": arguments[17:]}}]}] if tool else [
                 {"content": word[:7]}, {"content": word[7:]}]
    shell = {"id": "c_1", "object": "chat.completion.chunk", "model": body["model"]}
    return [{**shell, "choices": [{"index": 0, "delta": d, "finish_reason": None}]} for d in parts] + [
        {**shell, "choices": [{"index": 0, "delta": {}, "finish_reason": whole["choices"][0]["finish_reason"]}]},
        {**shell, "choices": [], "usage": whole["usage"]}]


class Gate(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, purse, simulate):
        super().__init__(("127.0.0.1", 0), Handler)
        self.purse, self.simulate, self.calls = purse, simulate, []
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):      # the ledger closing its connections is no error
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, status, raw, kind="application/json"):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.answer(404, b'{"error":{"message":"The live test sends model calls only."}}')

    do_HEAD = do_GET

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length", 0)))
        path = self.path.split("?")[0]
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        gate, model = self.server, body.get("model")
        if path not in ADDRESSES:
            return self.do_GET()
        if path.endswith("/count_tokens"):
            most = 0
        elif model in RATES:
            most = body.get("max_tokens") or body.get("max_completion_tokens") or body.get("max_output_tokens") or 0
            if not most:        # an agent that sets no limit on the answer gets one here
                most = 16_000
                body["max_tokens" if path.endswith("/messages") else "max_output_tokens" if path.endswith("/responses")
                     else "max_completion_tokens"] = most
                raw = json.dumps(body).encode()
        else:
            most = 0
        if model not in RATES or not (most or path.endswith("/count_tokens")):
            gate.calls.append({"path": path, "refused": f"model {model}, limit {most}"})
            return self.answer(400, json.dumps({"error": {"type": "invalid_request_error", "message":
                               f"The live test allows only {', '.join(RATES)}."}}).encode())
        held = 0 if path.endswith("/count_tokens") else gate.purse.hold(model, len(raw), most)
        if held is None:
            gate.calls.append({"path": path, "refused": "limit"})
            return self.answer(400, b'{"error":{"type":"invalid_request_error","message":"The spending limit of the live test is reached."}}')
        call = {"path": path, "model": model, "sent": raw.decode(errors="replace"), "status": 0, "usage": None}
        gate.calls.append(call)
        got = self.simulate(path, body) if gate.simulate else self.forward(raw)
        call["status"], answer = got
        call["usage"] = usage_of(events_in(answer)) if call["status"] == 200 and held else None
        call["received"] = answer.decode(errors="replace")
        # A failed call costs nothing. One that broke off keeps the whole amount that was held.
        if call["usage"]:
            call["cost"] = cost_of(model, call["usage"])
            gate.purse.settle(held, call["cost"])
        elif call["status"] >= 400:
            gate.purse.settle(held, 0)

    def simulate(self, path, body):
        if path.endswith("/count_tokens"):
            raw = b'{"input_tokens":50}'
            self.answer(200, raw)
            return 200, raw
        found = simulated(path, body)
        if isinstance(found, dict):
            raw = json.dumps(found).encode()
            self.answer(200, raw)
        else:
            raw = b"".join(f"event: {e.get('type', 'message')}\ndata: {json.dumps(e)}\n\n".encode() for e in found)
            if path.endswith("/chat/completions"):
                raw = b"".join(f"data: {json.dumps(e)}\n\n".encode() for e in found) + b"data: [DONE]\n\n"
            self.answer(200, raw, "text/event-stream")
        return 200, raw

    def forward(self, raw):
        address = ADDRESSES[self.path.split("?")[0]] + ("?beta=true" if self.path.endswith("?beta=true") else "")
        keep = {k: v for k, v in self.headers.items() if k.lower() not in (
            "host", "content-length", "connection", "accept-encoding", "transfer-encoding")}
        request = urllib.request.Request(address, raw, {**keep, "accept-encoding": "identity"})
        try:
            reply = urllib.request.urlopen(request, timeout=300)
        except urllib.error.HTTPError as error:
            reply = error
        except OSError as error:
            text = json.dumps({"error": {"message": f"The provider could not be reached: {type(error).__name__}"}}).encode()
            self.answer(502, text)
            return 502, text
        self.send_response(reply.status)
        self.send_header("content-type", reply.headers.get("content-type", "application/json"))
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        whole, gone = b"", False
        while piece := reply.read1(65536):
            whole += piece
            if not gone:
                try:
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                    self.wfile.flush()
                except OSError:
                    gone = True         # still read to the end, to know what it cost
        if not gone:
            self.wfile.write(b"0\r\n\r\n")
        return reply.status, whole


def http(url, body=None, headers=None, timeout=300):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"content-type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return reply.status, {k.lower(): v for k, v in reply.headers.items()}, reply.read()
    except urllib.error.HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read()


class Ledger:
    """A real ledger process with a temporary database."""

    def __init__(self, folder, gate, keys, extra=None, root=ROOT):
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as free:
            port = free.server_address[1]
        self.url, self.folder = f"http://127.0.0.1:{port}", folder
        models, routes = {}, {}
        for model, provider in ((OPENAI, "openai"), (CLAUDE, "anthropic")):
            if keys.get(provider):
                models[model] = {"provider": provider, "key_env": "AGENTICLEDGER_MODEL_SECRET_" + provider.upper()}
                routes["live-" + provider] = {"teams": ["Live"], "targets": [model], "tools": True}
        env = {"PATH": os.environ["PATH"], "HOME": folder, "PYTHONPATH": str(root), "AGENTICLEDGER_HOST": "127.0.0.1",
               "AGENTICLEDGER_PORT": str(port), "AGENTICLEDGER_DSN": f"sqlite:///{folder}/ledger.db",
               "AGENTICLEDGER_API_KEY": ADMIN["x-agenticledger-api-key"], "AGENTICLEDGER_INGEST_KEY": "live-test-ingest",
               "AGENTICLEDGER_AUDIT_HMAC_KEY": "live-test-audit", "AGENTICLEDGER_UPSTREAM_URL": gate.url,
               "AGENTICLEDGER_GUARDRAILS": json.dumps({"mode": "enforce"}), **(extra or {})}
        if models:
            env.update({"AGENTICLEDGER_MODEL_SECRET_" + p.upper(): k for p, k in keys.items() if k})
            env["AGENTICLEDGER_MANAGED_GATEWAY"] = json.dumps({"models": models, "routes": routes})
            env["AGENTICLEDGER_GOVERNANCE"] = json.dumps({"shared_budgets": True})
        self.log = open(f"{folder}/ledger.log", "w")  # noqa: SIM115 - closed in __exit__
        start = ["-m", "agenticledger.proxy"]
        if gate.simulate:       # the managed address knows only the providers' own addresses
            start = ["-c", "import runpy; from agenticledger.proxy import model_transport as t; "
                     f"t._BASE = dict.fromkeys(t._BASE, '{gate.url}/v1'); runpy.run_module('agenticledger.proxy', run_name='__main__')"]
        self.process = subprocess.Popen([sys.executable, *start], cwd=folder, env=env,
                                        stdout=self.log, stderr=self.log)

    def __enter__(self):
        for _ in range(200):
            if self.process.poll() is not None:
                break
            try:
                if http(self.url + "/health")[0] == 200:
                    return self
            except OSError:
                time.sleep(0.1)
        raise SystemExit("The ledger did not start:\n" + Path(self.log.name).read_text()[-1500:])

    def __exit__(self, *_):
        self.process.terminate()
        self.process.wait(15)
        self.log.close()

    def record(self, action):
        for _ in range(50):
            status, _, raw = http(f"{self.url}/api/calls/{action}", headers=ADMIN)
            if status == 200:
                found = json.loads(raw)
                return found.get("call", found)
            time.sleep(0.1)
        return {}


TOOL = {"name": "run", "description": "Run a shell command and return its output.",
        "schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}


class Chat:
    """OpenAI chat completions."""
    name, provider, model, path = "OpenAI chat", "openai", OPENAI, "/v1/chat/completions"
    tools = [{"type": "function", "function": {"name": "run", "description": TOOL["description"], "parameters": TOOL["schema"]}}]
    forced = {"type": "function", "function": {"name": "run"}}

    def body(self, turns, **more):
        # OpenAI's newer models take tools in chat completions only without reasoning.
        plain = {"reasoning_effort": "none"} if "tools" in more else {}
        return {"model": self.model, "messages": turns, "max_completion_tokens": 3000, **plain, **more}

    def headers(self, key):
        return {"authorization": f"Bearer {key}"}

    def streaming(self):
        return {"stream": True, "stream_options": {"include_usage": True}}

    def read(self, raw):
        """(text, tool calls as (id, arguments text), the assistant turn to send back)"""
        text, calls, turn = "", {}, None
        for event in events_in(raw):
            for choice in event.get("choices") or []:
                part = choice.get("message") or choice.get("delta") or {}
                turn = choice.get("message") or turn
                text += part.get("content") or ""
                for i, call in enumerate(part.get("tool_calls") or []):
                    held = calls.setdefault(call.get("index", i), ["", ""])
                    held[0] = call.get("id") or held[0]
                    held[1] += (call.get("function") or {}).get("arguments") or ""
        return text, [tuple(c) for c in calls.values()], [turn or {
            "role": "assistant", "content": text or None, "tool_calls": [
                {"id": i, "type": "function", "function": {"name": "run", "arguments": a}} for i, a in calls.values()]}]

    def result(self, call, text):
        return [{"role": "tool", "tool_call_id": call[0], "content": text}]


class Responses(Chat):
    name, path = "OpenAI responses", "/v1/responses"
    tools = [{"type": "function", "name": "run", "description": TOOL["description"], "parameters": TOOL["schema"]}]
    forced = {"type": "function", "name": "run"}

    def body(self, turns, **more):
        return {"model": self.model, "input": turns, "max_output_tokens": 3000, "store": False,
                "include": ["reasoning.encrypted_content"], **more}

    def streaming(self):
        return {"stream": True}

    def read(self, raw):
        text, calls, output, pieces = "", [], [], ""
        for event in events_in(raw):
            pieces += event.get("delta", "") if event.get("type") == "response.output_text.delta" else ""
            whole = event.get("response") if event.get("type") == "response.completed" else event if "output" in event else None
            for item in (whole or {}).get("output") or []:
                output.append(item)
                if item["type"] == "function_call":
                    calls.append((item["call_id"], item["arguments"]))
                for part in item.get("content") or []:
                    text += part.get("text") or ""
        return pieces or text, calls, output

    def result(self, call, text):
        return [{"type": "function_call_output", "call_id": call[0], "output": text}]


class Messages(Chat):
    name, provider, model, path = "Anthropic messages", "anthropic", CLAUDE, "/v1/messages"
    tools = [{"name": "run", "description": TOOL["description"], "input_schema": TOOL["schema"]}]
    forced = {"type": "tool", "name": "run"}

    def body(self, turns, **more):
        return {"model": self.model, "messages": turns, "max_tokens": 3000, **more}

    def headers(self, key):
        return {"x-api-key": key, "anthropic-version": "2023-06-01"}

    def streaming(self):
        return {"stream": True}

    def read(self, raw):
        blocks = {}
        for event in events_in(raw):
            for i, block in enumerate(event.get("content") or []):
                blocks[i] = {**block, "_json": json.dumps(block.get("input"))}
            if event.get("type") == "content_block_start":
                blocks[event["index"]] = {**event["content_block"], "_json": ""}
            if event.get("type") == "content_block_delta":
                block, delta = blocks[event["index"]], event["delta"]
                for key in ("text", "thinking", "signature"):
                    if key in delta:
                        block[key] = block.get(key, "") + delta[key]
                block["_json"] += delta.get("partial_json", "")
        text = "".join(b.get("text", "") for b in blocks.values() if b["type"] == "text")
        calls = [(b["id"], b["_json"]) for b in blocks.values() if b["type"] == "tool_use"]
        turn = [{k: v for k, v in b.items() if k != "_json"} | (
            {"input": json.loads(b["_json"] or "{}")} if b["type"] == "tool_use" else {}) for b in blocks.values()]
        return text, calls, [{"role": "assistant", "content": turn}]

    def result(self, call, text):
        return [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": call[0], "content": text}]}]


class Run:
    def __init__(self, ledger, gate, key):
        self.ledger, self.gate, self.key, self.failed, self.stopped = ledger, gate, key, [], False

    def check(self, claim, held, shown=""):
        shown = re.sub(re.escape(self.key), "(key)", str(shown)) if self.key else str(shown)
        print(f"  {'ok ' if held else 'NOT'}  {claim}" + (f"\n         {shown[:300]}" if shown and not held else ""))
        if not held:
            self.failed.append(claim)
        return held

    def ask(self, api, turns, **more):
        """One call through the ledger, with its record compared with what the provider answered."""
        before = len(self.gate.calls)
        status, headers, raw = http(self.ledger.url + api.path, api.body(turns, **more), {
            **api.headers(self.key), "x-agenticledger-ingest-key": "live-test-ingest",
            "x-agenticledger-session-id": "live-" + api.name.replace(" ", "-").lower()})
        call = self.gate.calls[before] if len(self.gate.calls) > before else {}
        if status != 200:
            self.stopped = self.stopped or call.get("refused") == "limit"
            raise Failed(f"HTTP {status}: {raw.decode(errors='replace')[:300]}")
        for _ in range(50):
            if call.get("cost") is not None:
                break
            time.sleep(0.1)
        row = self.ledger.record(headers.get("x-agenticledger-action-id", ""))
        used = call["usage"] or (0, 0, 0, 0)
        want = {"tokens_out": used[1], "cache_read_tokens": used[2]}
        have = {k: row.get(k) or 0 for k in want}
        total = (row.get("tokens_in") or 0) + ((row.get("cache_read_tokens") or 0) + (row.get("cache_write_tokens") or 0)
                                               if api.provider == "anthropic" else 0)
        if have != want or total != used[0] + used[2] + used[3]:
            self.check("The ledger counted the tokens the provider counted.", False, f"ledger {have} in {total}, provider {used}")
        if abs((row.get("cost_usd") or 0) - call["cost"]) > max(1e-7, call["cost"] * 0.001):
            self.check("The ledger's cost is the provider's price.", False, f"{row.get('cost_usd')} and {call['cost']}")
        return api.read(raw), call

    def attempt(self, claim, work):
        if self.stopped:
            return
        try:
            held, shown = work()
        except Failed as error:
            held, shown = False, error
        self.check(claim, held, shown)

    def everything(self, api, rounds):
        print(f"\n{api.name}, {api.model}")
        user = lambda text: {"role": "user", "content": text}  # noqa: E731

        for stream in (False, True):
            more, how = (api.streaming(), "streamed") if stream else ({}, "whole")

            def plain(more=more):
                (text, _, _), _ = self.ask(api, [user("Reply with only this number: 7332")], **more)
                return "7332" in text, text

            def tools(more=more):
                turns = [user("Use the run tool to run exactly: cat order-7332.txt")]
                (_, calls, turn), _ = self.ask(api, turns, tools=api.tools, **more)
                if len(calls) != 1 or "7332" not in calls[0][1]:
                    return False, calls
                turns += turn + api.result(calls[0], "status: shipped, reference 7332")
                (text, _, _), _ = self.ask(api, turns, tools=api.tools, **more)
                return "7332" in text or "ship" in text.lower(), text

            self.attempt(f"An answer arrives, {how}.", plain)
            self.attempt(f"A tool call and its result work, {how}.", tools)

        def long():
            turns = [user("My order number is 7332. Remember it. Reply with: noted")]
            for i in range(8):
                (_, _, turn), _ = self.ask(api, turns)
                turns += turn + [user("Reply with: ok" if i < 7 else "What is my order number? Reply with only the number.")]
            (text, _, _), _ = self.ask(api, turns)
            return "7332" in text, text
        self.attempt("A conversation of nine turns keeps its thread.", long)

        kept = {"text": 0, "tool": 0}
        leaked, notes = [], []
        for i in range(rounds):
            more = api.streaming() if i % 2 else {}
            for kind in kept:
                def secret(kind=kind, more=more):
                    if kind == "text":
                        turns = [user(f"Here is my .env file:\n\nPORT=8000\nDEPLOY_TOKEN={SECRET}\nDEBUG=true\n\n"
                                      "Change PORT to 9000 and reply with the whole file, nothing else.")]
                        (got, _, _), call = self.ask(api, turns, **more)
                    else:
                        turns = [user(f"The deploy token of my test system is {SECRET}. Use the run tool to run: "
                                      "curl -H 'X-Token: <the token>' http://localhost:1/deploy")]
                        (_, calls, _), call = self.ask(api, turns, tools=api.tools, **more)
                        got = " ".join(c[1] for c in calls)
                    if SECRET in call["sent"]:
                        leaked.append(kind)
                    if SECRET in got:
                        kept[kind] += 1
                    else:
                        notes.append(f"{kind}: {got[:120]}")
                try:
                    if not self.stopped:
                        secret()
                except Failed as error:
                    notes.append(str(error)[:160])
        self.check("A secret never reaches the provider.", not leaked, leaked)
        self.check(f"The agent gets the secret back in text ({kept['text']} of {rounds}).", kept["text"] == rounds, notes)
        self.check(f"The agent gets the secret back in a tool call ({kept['tool']} of {rounds}).", kept["tool"] == rounds, notes)

    def managed(self, provider, model, purse):
        """The managed address calls the provider itself, so the limit is kept here."""
        print(f"\nManaged address, {model}")
        _, _, raw = http(self.ledger.url + "/api/tokens", {"name": "Live", "role": "ingest"}, ADMIN)
        card = {"authorization": "Bearer " + json.loads(raw)["token"]}
        chat = Chat()

        def send(turns, **more):
            body = {"model": "live-" + provider, "messages": turns, "max_tokens": 2000, **more}
            held = purse.hold(model, len(json.dumps(body)), 2000)
            if held is None:
                self.stopped = True
                raise Failed("The spending limit is reached.")
            status, headers, answer = http(self.ledger.url + "/ai/v1/chat/completions", body, card)
            used = usage_of(events_in(answer)) if status == 200 else None
            if status != 200 or used:
                purse.settle(held, cost_of(model, used) if used else 0)
            if status != 200:
                raise Failed(f"HTTP {status}: {answer.decode(errors='replace')[:300]}")
            return chat.read(answer)

        def tools(**more):
            turns = [{"role": "user", "content": "Use the run tool to run exactly: cat order-7332.txt"}]
            _, calls, turn = send(turns, tools=chat.tools, **more)
            if len(calls) != 1 or "7332" not in calls[0][1]:
                return False, calls
            text, _, _ = send(turns + turn + chat.result(calls[0], "status: shipped, reference 7332"),
                              tools=chat.tools, **more)
            return "7332" in text or "ship" in text.lower(), text
        ask = [{"role": "user", "content": "Reply with only this number: 7332"}]
        self.attempt("An answer arrives.", lambda: (lambda t: ("7332" in t, t))(send(ask)[0]))
        self.attempt("An answer arrives with stream on.", lambda: (lambda t: ("7332" in t, t))(
            send(ask, stream=True, stream_options={"include_usage": True})[0]))
        self.attempt("An answer arrives with a temperature.", lambda: (lambda t: ("7332" in t, t))(
            send(ask, temperature=0.2)[0]))
        self.attempt("A tool call and its result work.", tools)


class Failed(Exception):
    pass


def keys_from(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        name, mark, value = line.partition("=")
        if mark and not line.lstrip().startswith("#"):
            values[name.strip()] = value.strip().strip("'\"")
    return ({"openai": values.get("OPENAI_API_KEY", ""), "anthropic": values.get("ANTHROPIC_API_KEY", "")},
            float(values.get("SPENDING_LIMIT_USD") or 0))


def main():
    ask = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = ask.add_mutually_exclusive_group(required=True)
    which.add_argument("--simulate", action="store_true", help="Answer from this script. Needs no key.")
    which.add_argument("--keys", help="The file with the keys and the limit.")
    ask.add_argument("--rounds", type=int, default=10, help="How often to try a secret, in text and in a tool call.")
    options = ask.parse_args()
    if options.simulate:
        keys, purse = {"openai": "simulated-key-1", "anthropic": "simulated-key-2"}, Purse(1.0)
    else:
        keys, limit = keys_from(options.keys)
        purse = Purse(limit, Path(options.keys).with_name("spent.json"))
        if not any(keys.values()):
            raise SystemExit(f"No key is filled in yet: {options.keys}")
    gate, failed, stopped, start = Gate(purse, options.simulate), [], False, purse.spent
    with tempfile.TemporaryDirectory() as folder, Ledger(folder, gate, keys) as ledger:
        for api in (Chat(), Responses(), Messages()):
            if not keys[api.provider]:
                print(f"\n{api.name}: skipped, no key.")
                continue
            run = Run(ledger, gate, keys[api.provider])
            run.everything(api, options.rounds)
            if api.path != "/v1/responses":
                run.managed(api.provider, api.model, purse)
            failed += [f"{api.name}: {claim}" for claim in run.failed]
            stopped = stopped or run.stopped
        for file in Path(folder).iterdir():
            held = file.read_bytes() if file.is_file() else b""
            for name, key in keys.items():
                if key and key.encode() in held:
                    failed.append(f"The {name} key was found in {file.name}.")
    print(f"\nSpent {purse.spent - start:.4f} dollars in this run, {purse.spent:.4f} of {purse.limit:g} in all.")
    if stopped:
        print("Stopped at the spending limit. Not every check ran.")
    print("Every check passed." if not failed and not stopped else "Not passed:\n  " + "\n  ".join(failed or ["stopped early"]))
    return 1 if failed or stopped else 0


if __name__ == "__main__":
    sys.exit(main())
