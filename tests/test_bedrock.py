"""AWS Bedrock through the adapter contract (0.10 Phase B): the InvokeModel
wire, model in the path, Anthropic-shaped bodies, binary event streams.
Signing is the upstream layer's job and is tested there."""

import httpx2 as httpx
import pytest

from agenticledger.proxy import providers
from agenticledger.proxy.normalize import normalize_request, normalize_response
from agenticledger.proxy.providers import eventstream as es
from agenticledger.proxy.stream import detect_stream_error, reconstruct_from_sse

from .conftest import ProxyClient

MODEL = "us.anthropic.claude-3-5-sonnet-20241022-v2:0"
INVOKE = f"model/{MODEL.replace(':', '%3A')}/invoke"
STREAM = f"model/{MODEL.replace(':', '%3A')}/invoke-with-response-stream"
BODY = {"anthropic_version": "bedrock-2023-05-31", "max_tokens": 256,
        "system": "You are the Bedrock worker.",
        "messages": [{"role": "user", "content": "ping"}]}


@pytest.fixture
def aws_env(monkeypatch):
    """Fake credentials through the standard chain: enough for SigV4 to
    sign, nothing a real AWS would accept."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATESTKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)


def _anthropic_json(text="pong", tokens_in=1000, tokens_out=100):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": MODEL,
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out}}


def _event_stream(text="hi there"):
    return (es.encode_chunk({"type": "message_start", "message": {"usage": {"input_tokens": 1000, "output_tokens": 1}}})
            + es.encode_chunk({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
            + es.encode_chunk({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}})
            + es.encode_chunk({"type": "content_block_stop", "index": 0})
            + es.encode_chunk({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 100}})
            + es.encode_chunk({"type": "message_stop"}))


def test_registry_routes_invoke_paths_to_bedrock():
    assert providers.for_path(INVOKE).wire == "bedrock-invoke"
    assert providers.for_path(STREAM).wire == "bedrock-invoke"
    assert providers.for_path(f"/r/night/3/{INVOKE}").wire == "bedrock-invoke"
    assert providers.captures(INVOKE) and providers.captures(STREAM)
    assert not providers.captures("model/x/foo")
    # Streaming is decided by the path, never by a body flag.
    assert providers.streams(STREAM, BODY) and not providers.streams(INVOKE, BODY)
    assert providers.for_path("v1/messages").wire == "anthropic-messages"


def test_request_takes_the_model_from_the_path():
    req = normalize_request(BODY, INVOKE)
    assert req.provider == "bedrock"
    assert req.model_id == MODEL                      # URL-decoded
    assert req.system_prompt == "You are the Bedrock worker."
    assert req.max_tokens == 256


def test_non_streaming_response_prices_as_the_claude_it_names():
    resp = normalize_response(_anthropic_json(), 12.0, MODEL)
    assert resp.content == "pong" and resp.tokens_in == 1000
    assert resp.cost_usd and resp.cost_usd > 0


def test_event_stream_reconstructs_and_prices():
    resp = reconstruct_from_sse(_event_stream(), 40.0, MODEL, path=STREAM)
    assert resp.content == "hi there"
    assert (resp.tokens_in, resp.tokens_out, resp.stop_reason) == (1000, 100, "end_turn")
    assert resp.cost_usd and resp.cost_usd > 0
    assert detect_stream_error(_event_stream(), path=STREAM) is None


def test_exception_frames_surface_as_stream_errors():
    raw = es.encode_chunk({"type": "message_start", "message": {"usage": {"input_tokens": 5}}}) \
        + es.encode_frame({":message-type": "exception", ":exception-type": "throttlingException"},
                          b'{"message": "Too many requests"}')
    assert detect_stream_error(raw, path=STREAM) == "Too many requests"


def test_invoke_call_is_captured_end_to_end(proxy, aws_env):
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    resp = client.post(f"/{INVOKE}", json=BODY, headers={"x-agenticledger-session-id": "br-1"})
    assert resp.status_code == 200
    assert resp.json()["content"][0]["text"] == "pong"   # passthrough unchanged
    record = client.get(f"/explain/{resp.headers['x-agenticledger-action-id']}").json()
    assert record["provider"] == "bedrock"
    assert record["model_id"] == MODEL
    assert record["cost_usd"] and record["cost_usd"] > 0


def test_streaming_invoke_passes_bytes_through_and_captures_the_text(proxy, aws_env):
    raw = _event_stream("streamed pong")
    client = proxy(handler=lambda r: httpx.Response(
        200, content=raw, headers={"content-type": "application/vnd.amazon.eventstream"}))
    resp = client.post(f"/{STREAM}", json=BODY, headers={"x-agenticledger-session-id": "br-2"})
    assert resp.status_code == 200
    assert resp.content == raw                           # the client decodes the frames itself
    rows = client.get("/session/br-2").json()
    assert len(rows) == 1
    assert rows[0]["content"] == "streamed pong"
    assert rows[0]["tokens_in"] == 1000 and rows[0]["cost_usd"] > 0


# ── Part 2: the ledger signs with its own credentials ────────────────────────

def test_ledger_resigns_with_its_own_credentials_and_strips_the_clients(proxy, aws_env):
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    resp = client.post(f"/{INVOKE}", json=BODY, headers={
        # What a boto3 / Claude Code client sends: a signature for the LEDGER's host.
        "authorization": "AWS4-HMAC-SHA256 Credential=AKIACLIENT/20260101/us-west-2/bedrock/aws4_request, Signature=junk",
        "x-amz-date": "20260101T000000Z",
        "x-amz-security-token": "client-session-token",
    })
    assert resp.status_code == 200
    sent = client.upstream.requests[-1]
    auth = sent.headers["authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIATESTKEY/")
    assert "/us-east-1/bedrock/aws4_request" in auth
    assert "AKIACLIENT" not in auth                          # the client's identity never travels
    assert sent.headers.get("x-amz-security-token") is None  # nor its session token
    assert sent.headers["x-amz-date"] != "20260101T000000Z"  # freshly signed
    assert sent.url.host == "bedrock-runtime.us-east-1.amazonaws.com"


def test_streaming_calls_are_signed_too(proxy, aws_env):
    raw = _event_stream()
    client = proxy(handler=lambda r: httpx.Response(
        200, content=raw, headers={"content-type": "application/vnd.amazon.eventstream"}))
    assert client.post(f"/{STREAM}", json=BODY).status_code == 200
    assert client.upstream.requests[-1].headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIATESTKEY/")


def test_without_credentials_bedrock_is_refused_with_the_fix_named(proxy, monkeypatch):
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    resp = client.post(f"/{INVOKE}", json=BODY)
    assert resp.status_code == 502
    assert resp.json()["error"]["type"] == "upstream_not_configured"
    assert "credentials" in resp.json()["error"]["message"]
    assert client.upstream.requests == []


def test_anonymous_agents_never_share_a_fallback_session(proxy, aws_env):
    """#103, found live: Claude Code's anonymous Bedrock utility calls and
    OpenClaw's headerless calls both fell into auto-<date>, and the run
    rides the session, so a stranger's calls were filed under
    openclaw-main. The fallback bucket is per-agent now."""
    calls = {"openclaw": {"system": "You are a personal assistant running inside OpenClaw. Be brief.",
                          "messages": [{"role": "user", "content": "hb"}], "max_tokens": 64},
             "anon": dict(BODY)}
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    # OpenClaw-shaped call, headerless, on the anthropic wire with explicit run.
    client.post("/r/openclaw-main/1/v1/messages", json=calls["openclaw"])
    # An anonymous Bedrock call: no headers, no fingerprint, no session id.
    client.post(f"/{INVOKE}", json=calls["anon"])

    sessions = {s["session_id"]: s for s in client.get("/api/sessions").json()}
    openclaw_sessions = [k for k in sessions if "openclaw" in k]
    anon_sessions = [k for k in sessions if "unattributed" in k or "bedrock" in k or "unnamed-" in k]
    assert openclaw_sessions and anon_sessions
    assert set(openclaw_sessions).isdisjoint(anon_sessions)
    # And the stranger's call did not inherit openclaw-main.
    anon = sessions[anon_sessions[0]]
    assert anon.get("run_id") != "openclaw-main"


def test_gateway_mode_forwards_bedrock_calls_as_sent(proxy, monkeypatch):
    """A company gateway does Bedrock's authentication itself: the ledger
    forwards the call with the agent's own headers, signs nothing, and
    needs no AWS credentials. Found on user zero's company laptop."""
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()),
                   bedrock_gateway_url="https://gateway.corp.test")
    # The gateway client is the one that must reach the mock upstream.
    client.app.state.client_bedrock_gateway = httpx.AsyncClient(
        transport=httpx.MockTransport(client.upstream), base_url="https://gateway.corp.test")
    resp = client.post(f"/{INVOKE}", json=BODY,
                       headers={"x-agenticledger-session-id": "gw-1",
                                "authorization": "Bearer corp-gateway-token",
                                "x-corp-trace": "abc"})
    assert resp.status_code == 200, resp.text
    sent = client.upstream.requests[-1]
    assert sent.url.host == "gateway.corp.test" and sent.url.path.endswith("/invoke")
    assert sent.headers["authorization"] == "Bearer corp-gateway-token"
    assert sent.headers["x-corp-trace"] == "abc"
    assert "x-amz-date" not in sent.headers and "x-agenticledger-session-id" not in sent.headers
    record = client.get(f"/explain/{resp.headers['x-agenticledger-action-id']}").json()
    assert record["provider"] == "bedrock" and record["model_id"] == MODEL
    assert "forwarding as sent to the gateway" in client.get("/health").json()["bedrock"]


def test_without_credentials_the_refusal_names_gateway_mode(proxy, monkeypatch):
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    resp = client.post(f"/{INVOKE}", json=BODY)
    assert resp.status_code == 502
    assert "AGENTICLEDGER_BEDROCK_GATEWAY_URL" in resp.json()["error"]["message"]


def test_local_signing_requires_trusted_caller_or_ingest_key(proxy, aws_env, monkeypatch):
    """The ledger's AWS identity is lent to a trusted local caller or a
    validated ingest credential, and to nobody else."""
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    forwarded = {"x-forwarded-for": "192.0.2.1"}
    rebound = "attacker.example:8000"
    path = f"/r/test/1/{INVOKE}"
    for headers in (
        forwarded,
        {"origin": "https://unrelated.example"},
        # DNS rebinding, without and with the headers a browser page sends.
        {"host": rebound},
        {"host": rebound, "origin": f"http://{rebound}", "sec-fetch-site": "same-origin"},
        # A reverse proxy on the ledger's own machine that forwards nothing.
        {"host": "ledger.internal.example.com"},
        {"x-forwarded-host": "ledger.internal.example.com"},
    ):
        for target in (path, f"/{STREAM}"):
            assert client.post(target, json=BODY, headers=headers).status_code == 403, headers
    assert not client.upstream.requests
    # The SDK on the ledger's own machine still signs with no key.
    for host in ("localhost:8000", "127.0.0.1:8000"):
        local = client.post(path, json=BODY, headers={"host": host})
        assert local.status_code == 200
        assert "AWS4-HMAC-SHA256" in client.upstream.last_request.headers["authorization"]
    monkeypatch.setenv("AGENTICLEDGER_INGEST_KEY", "trusted")
    keyed = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    headers = {**forwarded, "x-agenticledger-ingest-key": "trusted"}
    assert keyed.post(path, json=BODY, headers=headers).status_code == 200
    assert "AWS4-HMAC-SHA256" in keyed.upstream.last_request.headers["authorization"]


@pytest.mark.parametrize("peer", ["172.17.0.1", "192.168.1.50", "127.0.0.1"])
def test_gateway_mode_lends_nothing_so_any_caller_may_use_it(proxy, aws_env, peer):
    """Gateway mode forwards the agent's own headers and signs nothing, so
    a container bridge or LAN caller needs no ledger key. That holds even
    when the ledger also has AWS credentials: they stay out of the call."""
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()),
                   bedrock_gateway_url="https://gateway.corp.test")
    assert client.app.state.bedrock_signer is not None
    client.app.state.client_bedrock_gateway = httpx.AsyncClient(
        transport=httpx.MockTransport(client.upstream), base_url="https://gateway.corp.test")
    caller = ProxyClient(client.app, client=(peer, 40000))
    own = {"authorization": "Bearer corp-gateway-token", "host": "host.docker.internal:8000"}
    streamed = httpx.Response(200, content=_event_stream(),
                              headers={"content-type": "application/vnd.amazon.eventstream"})
    for target, reply in ((f"/{INVOKE}", None), (f"/{STREAM}", streamed)):
        if reply is not None:
            client.upstream.set(reply)
        resp = caller.post(target, json=BODY, headers=own)
        assert resp.status_code == 200, resp.text
        sent = client.upstream.last_request
        assert sent.url.host == "gateway.corp.test"
        assert sent.headers["authorization"] == "Bearer corp-gateway-token"
        assert "x-amz-date" not in sent.headers and "x-amz-security-token" not in sent.headers


def test_a_page_on_another_site_cannot_borrow_the_ledgers_aws_identity(proxy, aws_env):
    """A page can attach any Authorization header it likes to a request to
    localhost. That passes the relay's forged-write check, so the signing
    check has to refuse it on its own."""
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    for page in ({"origin": "https://evil.example"}, {"origin": "null"},
                 {"sec-fetch-site": "cross-site"}, {"origin": "vscode-webview://abc"}):
        resp = client.post(f"/{INVOKE}", json=BODY, headers={
            "host": "localhost:8000", "authorization": "Bearer x", **page})
        assert resp.status_code == 403, page
        assert resp.json()["error"]["type"] == "permission_error"
        assert "x-agenticledger-ingest-key" in resp.json()["error"]["message"]
    assert not client.upstream.requests


def test_a_remote_caller_is_not_told_the_ledger_signs_when_it_cannot(proxy, monkeypatch):
    """With no AWS credentials and no gateway the ledger lends nothing. A
    container or LAN caller gets the message that names the real fix, the
    same one a local caller gets, not a request for an ingest key."""
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    caller = ProxyClient(client.app, client=("172.17.0.1", 40000))
    resp = caller.post(f"/{INVOKE}", json=BODY, headers={"host": "host.docker.internal:8000"})
    assert resp.status_code == 502
    assert resp.json()["error"]["type"] == "upstream_not_configured"
    assert "AGENTICLEDGER_BEDROCK_GATEWAY_URL" in resp.json()["error"]["message"]
    assert client.upstream.requests == []


def test_credentials_that_appear_later_are_still_lent_only_to_a_trusted_caller(proxy, monkeypatch, aws_env):
    """The signer is retried when credentials show up after start. The
    remote caller that triggers the retry is refused, not signed for."""
    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    client.app.state.bedrock_signer = None
    caller = ProxyClient(client.app, client=("172.17.0.1", 40000))
    resp = caller.post(f"/{INVOKE}", json=BODY, headers={"host": "host.docker.internal:8000"})
    assert resp.status_code == 403
    assert client.app.state.bedrock_signer is not None
    assert client.upstream.requests == []


def test_credentials_that_appear_while_the_body_arrives_are_not_lent(proxy, monkeypatch, aws_env):
    """A remote caller with no key passes the gate while the ledger has no
    AWS credentials, then holds its upload open until the owner signs in.
    The request must still not be signed."""
    from starlette.requests import Request

    from agenticledger.proxy.bedrock_auth import BedrockSigner

    client = proxy(handler=lambda r: httpx.Response(200, json=_anthropic_json()))
    signer = client.app.state.bedrock_signer
    assert signer is not None
    client.app.state.bedrock_signer = None
    monkeypatch.setattr(BedrockSigner, "from_environment", classmethod(lambda cls: None))
    original = Request.stream

    async def stream(self):
        self.app.state.bedrock_signer = signer   # credentials turn up mid-upload
        async for chunk in original(self):
            yield chunk

    monkeypatch.setattr(Request, "stream", stream)
    caller = ProxyClient(client.app, client=("192.168.1.77", 40000))
    for target in (f"/{INVOKE}", f"/{STREAM}"):
        client.app.state.bedrock_signer = None
        resp = caller.post(target, json=BODY, headers={"host": "ledger.lan:8000"})
        assert resp.status_code == 403, target
        assert "ingest key" in resp.json()["error"]["message"]
    assert client.upstream.requests == []
    # A caller on the ledger's own machine in the same moment is signed for.
    client.app.state.bedrock_signer = None
    local = client.post(f"/{INVOKE}", json=BODY, headers={"host": "localhost:8000"})
    assert local.status_code == 200
    assert "AWS4-HMAC-SHA256" in client.upstream.last_request.headers["authorization"]
