"""The remote guard: a trusted local caller keeps the zero-config open
dashboard; everyone else must present the auto-generated pairing key.

A trusted local caller is one thing, defined once: the connection comes from
loopback, no forwarding header says otherwise, and the Host header names this
machine by a loopback name. A loopback connection under any other name (DNS
rebinding, or a reverse proxy on this machine) is a remote caller."""

import json

import httpx2
import pytest
from httpx2 import ASGITransport, AsyncClient

from agenticledger.proxy.auth import (
    bind_is_local,
    client_is_local,
    host_names_this_machine,
    load_or_create_pairing_key,
    site_key,
)

from .conftest import openai_response

REBOUND = "attacker.example:8000"      # a page whose name was re-pointed at 127.0.0.1
PUBLIC = "ledger.internal.example.com"  # the name a reverse proxy serves the ledger under
HOOK = {"session_id": "forged-1", "hook_event_name": "PostToolUse", "tool_name": "Read",
        "tool_input": {"file_path": "demo.txt"}, "tool_response": "hello"}
CHAT = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}


def _pairing_key(tmp_path):
    return next(tmp_path.rglob("pairing.key")).read_text().strip()


def test_client_is_local_knows_its_neighbors():
    assert client_is_local("127.0.0.1")
    assert client_is_local("::1")
    assert client_is_local("localhost")
    assert client_is_local(None)           # ASGI embedding, no network peer
    assert not client_is_local("192.168.1.44")
    assert not client_is_local("203.0.113.9")
    # No name is special-cased for a test harness.
    assert not client_is_local("testclient")


@pytest.mark.parametrize("host, local", [
    ("localhost", True), ("localhost:8000", True), ("LOCALHOST.:8000", True),
    ("ledger.localhost:8000", True), ("127.0.0.1:8000", True), ("127.9.8.7", True),
    ("[::1]:8000", True),
    ("attacker.example:8000", False), ("ledger.internal.example.com", False),
    ("localhost.attacker.example", False), ("127.0.0.1.attacker.example", False),
    ("192.168.1.44:8000", False), ("0.0.0.0:8000", False), ("testserver", False),
    ("attacker.example@localhost", False), ("", False), (None, False),
])
def test_host_header_names_this_machine(host, local):
    assert host_names_this_machine(host) is local


@pytest.mark.parametrize("host", [
    "attacker.example .localhost", "attacker.example\t.localhost",
    "localhost:8000, attacker.example", "localhost attacker.example", " localhost",
])
def test_a_malformed_host_never_names_this_machine(host):
    assert host_names_this_machine(host) is False


def test_site_key_normalises_default_ports():
    assert site_key("https://ledger.example") == site_key("https://ledger.example:443/app")
    assert site_key("http://localhost:80") == site_key("http://LOCALHOST/")
    assert site_key("http://localhost:8000") != site_key("http://localhost:9999")
    assert site_key("http://localhost:8000") != site_key("http://other.example:8000")
    assert site_key("null") is None and site_key("file:///x") is None and site_key("") is None


def test_bind_is_local():
    assert bind_is_local("127.0.0.1") and bind_is_local("localhost") and bind_is_local("[::1]")
    assert not bind_is_local("0.0.0.0") and not bind_is_local("::") and not bind_is_local("192.168.1.5")


def test_pairing_key_is_stable_across_restarts(tmp_path):
    first = load_or_create_pairing_key(tmp_path / "pairing.key")
    second = load_or_create_pairing_key(tmp_path / "pairing.key")
    assert first == second
    assert first.startswith("agl_")


@pytest.fixture
def guarded_app(tmp_path, monkeypatch):
    # The app reads the key from the home state dir; point home at tmp.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AGENTICLEDGER_API_KEY", raising=False)
    from agenticledger.proxy.app import create_app
    app = create_app("http://upstream.invalid", f"sqlite:///{tmp_path}/t.db")
    key = (tmp_path / ".agenticledger" / "pairing.key").read_text().strip()
    return app, key


@pytest.mark.asyncio
async def test_loopback_stays_open_remote_needs_the_key(guarded_app):
    app, key = guarded_app
    async with app.router.lifespan_context(app):
        local = AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 9)),
                            base_url="http://localhost:8000")
        remote = AsyncClient(transport=ASGITransport(app=app, client=("203.0.113.9", 9)),
                             base_url="http://t")
        assert (await local.get("/api/sessions")).status_code == 200
        # Forwarding metadata must never promote a remote peer to local.
        for field in ("cf-connecting-ip", "x-forwarded-for"):
            response = await remote.get("/api/sessions", headers={field: "127.0.0.1"})
            assert response.status_code == 401
        denied = await remote.get("/api/sessions")
        assert denied.status_code == 401
        assert "agenticledger share" in denied.json()["detail"]
        assert (await remote.get("/api/sessions",
                                 headers={"x-agenticledger-api-key": key})).status_code == 200
        # The right key in the URL is still refused, and told why (0.15).
        in_url = await remote.get(f"/api/sessions?api_key={key}")
        assert in_url.status_code == 401
        assert "Keys in the URL are not accepted" in in_url.json()["detail"]
        # A wrong key is a wrong key.
        assert (await remote.get("/api/sessions",
                                 headers={"x-agenticledger-api-key": "agl_wrong"})).status_code == 401
        # A paired remote device gets its live socket through a ticket
        # minted over the header; the ticket is all the socket URL carries.
        minted = await remote.post("/api/ws/ticket", headers={"x-agenticledger-api-key": key})
        assert minted.status_code == 200 and minted.json()["ticket"]
        assert (await remote.post("/api/ws/ticket")).status_code == 401
        await local.aclose()
        await remote.aclose()


@pytest.mark.asyncio
async def test_explicit_api_key_mode_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    from agenticledger.proxy.app import create_app
    app = create_app("http://upstream.invalid", f"sqlite:///{tmp_path}/t.db")
    async with app.router.lifespan_context(app):
        local = AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 9)),
                            base_url="http://localhost:8000")
        # With an explicit key even loopback must authenticate — as before.
        assert (await local.get("/api/sessions")).status_code == 401
        assert (await local.get("/api/sessions",
                                headers={"x-agenticledger-api-key": "master-key"})).status_code == 200
        await local.aclose()


@pytest.mark.asyncio
async def test_tunnel_visitors_are_remote_even_from_loopback(guarded_app):
    """cloudflared/nginx deliver visitors FROM 127.0.0.1 — the forwarded
    client header must decide, or `share` hands strangers the open board."""
    app, key = guarded_app
    async with app.router.lifespan_context(app):
        tunneled = AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 9)),
                               base_url="http://t")
        hdr = {"x-forwarded-for": "203.0.113.9"}
        mixed = {"x-forwarded-for": "127.0.0.1, 203.0.113.9", "cf-connecting-ip": "::1"}
        assert (await tunneled.get("/api/sessions", headers=mixed)).status_code == 401
        assert (await tunneled.get("/api/sessions", headers=hdr)).status_code == 401
        keyed = {**hdr, "x-agenticledger-api-key": key}
        assert (await tunneled.get("/api/sessions", headers=keyed)).status_code == 200
        assert (await tunneled.get("/api/whoami", headers=hdr)).status_code == 401
        ok = await tunneled.get("/api/whoami", headers=keyed)
        assert ok.status_code == 200
        assert ok.json()["source"] == "pairing-key"
        await tunneled.aclose()


@pytest.mark.asyncio
async def test_pairing_info_is_gated_and_keyed(guarded_app, tmp_path):
    """/api/share and its QR carry the key — open to the local machine,
    refused to keyless remote callers."""
    app, key = guarded_app
    async with app.router.lifespan_context(app):
        local = AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 9)),
                            base_url="http://localhost:8000")
        remote = AsyncClient(transport=ASGITransport(app=app, client=("203.0.113.9", 9)),
                             base_url="http://t")
        assert (await remote.get("/api/share")).status_code == 401
        info = await local.get("/api/share")
        assert info.status_code == 200
        body = info.json()
        assert body["keyed"] is True
        # The key rides in the fragment, never the query string.
        assert body["wifi_url"] is None or f"/app#key={key}" in body["wifi_url"]
        qr = await local.get("/api/share/qr.svg")
        # 404 is legitimate on a runner with no LAN address; otherwise SVG.
        assert qr.status_code in (200, 404)
        if qr.status_code == 200:
            assert qr.headers["content-type"].startswith("image/svg")
            assert b"<svg" in qr.content[:200] or b"svg" in qr.content[:200]
        await local.aclose()
        await remote.aclose()


def test_legacy_remote_key_file_is_adopted(tmp_path):
    """The key file was born as remote.key; the pairing-key rename must not
    silently un-pair every device that holds the old secret."""
    legacy = tmp_path / "remote.key"
    legacy.write_text("agl_legacy-secret\n")
    key = load_or_create_pairing_key(tmp_path / "pairing.key")
    assert key == "agl_legacy-secret"
    assert not legacy.exists()


@pytest.mark.parametrize("headers", [
    {"origin": "https://unrelated.example"},
    {"origin": "null"},
    {"origin": "http://localhost:9999"},
    {"origin": "http://localhost", "sec-fetch-site": "cross-site"},
    {"origin": "http://localhost", "sec-fetch-site": "same-site"},
    {"sec-fetch-site": "cross-site"},
    {"referer": "http://unrelated.example/page"},
    {"origin": "http://localhost", "x-forwarded-host": "unrelated.example"},
])
def test_page_on_another_site_cannot_use_loopback_trust(proxy, headers):
    from starlette.websockets import WebSocketDisconnect

    client = proxy()
    client.app.state.restart_hook = lambda: None
    for url in ("/api/stop", "/api/restart", "/api/ws/ticket"):
        assert client.post(url, headers=headers).status_code in (401, 403)
    assert not client.app.state.calls_stopped
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws", headers=headers):
        pytest.fail("untrusted socket connected")


def test_same_origin_works_and_cross_origin_does_not_spend_ticket(proxy):
    from starlette.websockets import WebSocketDisconnect

    client = proxy()
    headers = {"origin": "http://localhost", "sec-fetch-site": "same-origin"}
    ticket = client.post("/api/ws/ticket", headers=headers).json()["ticket"]
    path = f"/ws?ticket={ticket}"
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(path, headers={"origin": "null"}):
        pytest.fail("cross-origin socket connected")
    with client.websocket_connect(path, headers=headers):
        pass
    assert client.post("/api/stop", headers=headers).status_code == 200


# ── DNS rebinding and a reverse proxy on this machine ────────────────────────
# Both reach the ledger over loopback under a name that is not this machine's.

@pytest.mark.parametrize("browser", [
    {},                                                    # a rebinding GET sends none
    {"origin": f"http://{REBOUND}", "sec-fetch-site": "same-origin"},
    {"referer": f"http://{REBOUND}/"},
], ids=["no-browser-headers", "origin", "referer"])
@pytest.mark.parametrize("host", [REBOUND, PUBLIC])
def test_loopback_peer_under_a_foreign_name_is_a_remote_caller(proxy, tmp_path, host, browser):
    from starlette.websockets import WebSocketDisconnect

    client = proxy()
    key = _pairing_key(tmp_path)
    client.app.state.restart_hook = lambda: pytest.fail("restarted")
    headers = {"host": host, **browser}
    if "origin" in browser:
        headers["origin"] = f"http://{host}"
    if "referer" in browser:
        headers["referer"] = f"http://{host}/"

    assert client.get("/api/sessions", headers=headers).status_code == 401
    assert client.get("/api/whoami", headers=headers).status_code == 401
    share = client.get("/api/share", headers=headers)
    assert share.status_code == 401 and key not in share.text
    assert client.get("/api/share/qr.svg", headers=headers).status_code == 401
    for url in ("/api/stop", "/api/restart", "/api/ws/ticket"):
        assert client.post(url, headers=headers).status_code == 401
    assert not client.app.state.calls_stopped
    with pytest.raises(WebSocketDisconnect) as closed, \
            client.websocket_connect(f"ws://{host}/ws", headers=browser and headers):
        pytest.fail("socket connected without a key")
    assert closed.value.code == 4401

    # The same caller on the machine's own name is let in: the name is the difference.
    assert client.get("/api/sessions").status_code == 200
    assert client.get("/api/whoami").json()["source"] == "open"


def test_rebinding_page_cannot_write_through_ingest_or_relay(proxy):
    client = proxy(handler=lambda r: httpx2.Response(200, json=openai_response()))
    page = {"host": REBOUND, "origin": f"http://{REBOUND}", "sec-fetch-site": "same-origin"}
    hook = client.post("/v1/hooks/claude-code", content=json.dumps(HOOK), headers=page)
    assert hook.status_code == 403
    for path in ("/v1/traces", "/v1/logs", "/v1/metrics"):
        assert client.post(path, json={}, headers=page).status_code == 403
    # A rebinding page can attach any header it likes, a key included.
    relayed = client.post("/v1/chat/completions", json=CHAT,
                          headers={**page, "authorization": "Bearer sk-any"})
    assert relayed.status_code == 403
    assert client.upstream.requests == []
    assert client.get("/api/sessions").json() == []


def test_agents_reach_the_relay_and_ingest_under_any_host(proxy):
    """No browser headers means an agent, an SDK or a hook, not a page.
    The open relay serves it whatever name it used: a container reaching
    the host, a LAN name, a reverse proxy. Its own provider key travels."""
    client = proxy(handler=lambda r: httpx2.Response(200, json=openai_response()))
    for host in ("host.docker.internal:8000", PUBLIC, REBOUND, "192.168.1.5:8000"):
        hook = client.post("/v1/hooks/claude-code", json={**HOOK, "session_id": "real-1"},
                           headers={"host": host})
        assert hook.status_code == 200
        chat = client.post("/v1/chat/completions", json=CHAT,
                           headers={"host": host, "authorization": "Bearer sk-own"})
        assert chat.status_code == 200
        assert client.upstream.last_request.headers["authorization"] == "Bearer sk-own"
    assert any(s["session_id"] == "real-1" for s in client.get("/api/sessions").json())


def test_a_node_agent_in_a_container_reaches_the_relay_and_ingest(proxy):
    """Node's built-in fetch sends Sec-Fetch-Mode: cors on every request
    (OpenClaw does, see tests/fixtures/wire). Docker Desktop delivers a
    container's calls from loopback under host.docker.internal. That is an
    agent, not a rebinding page, and it must not be refused."""
    client = proxy(handler=lambda r: httpx2.Response(200, json=openai_response()))
    node = {"sec-fetch-mode": "cors", "accept-language": "*", "user-agent": "node"}
    for host in ("host.docker.internal:8000", "ledger.test:8000"):
        hook = client.post("/v1/hooks/claude-code", json={**HOOK, "session_id": "node-1"},
                           headers={**node, "host": host})
        assert hook.status_code == 200
        chat = client.post("/v1/chat/completions", json=CHAT,
                           headers={**node, "host": host, "authorization": "Bearer sk-own"})
        assert chat.status_code == 200
        assert client.post("/v1/traces", json={}, headers={**node, "host": host}).status_code != 403
    assert len(client.upstream.requests) == 2
    # A rebinding page still cannot: its POST carries Origin.
    page = {"host": REBOUND, "origin": f"http://{REBOUND}", "sec-fetch-mode": "cors"}
    assert client.post("/v1/chat/completions", json=CHAT, headers=page).status_code == 403
    assert len(client.upstream.requests) == 2


# ── Pages on another site cannot write records ───────────────────────────────

@pytest.mark.parametrize("page", [
    {"origin": "https://evil.example", "sec-fetch-site": "cross-site"},
    {"origin": "null"},
    {"sec-fetch-site": "cross-site", "sec-fetch-mode": "no-cors"},
    {"referer": "https://evil.example/"},
])
def test_page_on_another_site_cannot_write_records(proxy, page):
    client = proxy(handler=lambda r: httpx2.Response(200, json=openai_response()))
    plain = {**page, "content-type": "text/plain"}
    assert client.post("/v1/hooks/claude-code", content=json.dumps(HOOK),
                       headers=plain).status_code == 403
    for path in ("/v1/traces", "/v1/logs", "/v1/metrics"):
        assert client.post(path, content="{}", headers=plain).status_code == 403
    assert client.post("/v1/chat/completions", content=json.dumps(CHAT),
                       headers=plain).status_code == 403
    assert client.upstream.requests == []
    assert client.get("/api/sessions").json() == []


def test_ledgers_own_page_and_desktop_apps_keep_writing(proxy):
    client = proxy(handler=lambda r: httpx2.Response(200, json=openai_response()))
    own = {"origin": "http://localhost", "sec-fetch-site": "same-origin"}
    # The dashboard's own demo request.
    assert client.post("/v1/chat/completions", json=CHAT, headers=own).status_code == 200
    # A desktop app with a page-like Origin and its own provider key. A real
    # page on another site cannot attach that header.
    app_like = {"origin": "null", "authorization": "Bearer sk-own"}
    assert client.post("/v1/chat/completions", json=CHAT, headers=app_like).status_code == 200
    assert len(client.upstream.requests) == 2


def test_ingest_key_still_opens_ingest_for_a_keyed_caller(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_INGEST_KEY", "ingest-secret")
    client = proxy()
    keyed = {"x-agenticledger-ingest-key": "ingest-secret", "host": PUBLIC,
             "origin": "https://evil.example"}
    assert client.post("/v1/hooks/claude-code", json=HOOK, headers=keyed).status_code == 200
    assert client.post("/v1/hooks/claude-code", json=HOOK,
                       headers={"host": PUBLIC}).status_code == 401


# ── Local browser access under every loopback name ───────────────────────────

@pytest.mark.parametrize("host, origin", [
    ("localhost:8000", "http://localhost:8000"),
    ("127.0.0.1:8000", "http://127.0.0.1:8000"),
    ("[::1]:8000", "http://[::1]:8000"),
    ("ledger.localhost:8000", "http://ledger.localhost:8000"),
    ("localhost", "http://localhost:80"),          # explicit default port
    ("localhost:80", "http://localhost"),
    ("localhost:5173", "http://localhost:5173"),   # the dev server's proxy keeps Host
])
def test_local_browser_is_trusted_under_any_loopback_name(proxy, host, origin):
    client = proxy()
    headers = {"host": host, "origin": origin, "sec-fetch-site": "same-origin"}
    assert client.get("/api/sessions", headers=headers).status_code == 200
    assert client.get("/api/whoami", headers=headers).json()["source"] == "open"
    ticket = client.post("/api/ws/ticket", headers=headers)
    assert ticket.status_code == 200
    # (Host goes in as a header: the test client cannot parse an IPv6 socket URL.)
    with client.websocket_connect("/ws", headers={"host": host, "origin": origin}):
        pass


def test_quick_start_commands_work_without_a_key(proxy):
    """The README's first three curl commands, as curl sends them."""
    client = proxy()
    curl = {"host": "127.0.0.1:8000", "user-agent": "curl/8.7.1", "accept": "*/*"}
    assert client.get("/readyz", headers=curl).status_code == 200
    sent = client.post("/v1/hooks/claude-code", json={**HOOK, "session_id": "ledger-demo"},
                       headers=curl)
    assert sent.status_code == 200
    events = client.get("/api/sessions/ledger-demo/events", headers=curl)
    assert events.status_code == 200 and "Read" in events.text
    listed = client.get("/api/sessions", headers={**curl, "host": "localhost:8000"})
    assert listed.status_code == 200 and listed.json()[0]["session_id"] == "ledger-demo"


# ── Behind an HTTPS reverse proxy or tunnel ──────────────────────────────────
# The proxy ends TLS and hands the ledger plain http from loopback.

PROXIED = {"host": PUBLIC, "x-forwarded-proto": "https", "x-forwarded-for": "203.0.113.9"}
PAGE = {"origin": f"https://{PUBLIC}", "sec-fetch-site": "same-origin"}


@pytest.mark.parametrize("proxied", [
    PROXIED,
    {"host": PUBLIC, "x-forwarded-for": "203.0.113.9"},          # proxy does not say https
    {"host": PUBLIC},                                              # proxy says nothing at all
    {"host": "127.0.0.1:8000", "x-forwarded-host": PUBLIC, "x-forwarded-proto": "https",
     "x-real-ip": "203.0.113.9"},                                  # proxy rewrites Host
], ids=["forwarded-proto", "no-proto", "host-only", "forwarded-host"])
def test_paired_device_works_behind_an_https_reverse_proxy(proxy, tmp_path, proxied):
    from starlette.websockets import WebSocketDisconnect

    client = proxy()
    key = _pairing_key(tmp_path)
    page = {**proxied, **PAGE}
    # No key: a visitor through the proxy is remote, whatever the proxy forwards.
    assert client.get("/api/sessions", headers=page).status_code == 401
    assert client.get("/api/whoami", headers=page).status_code == 401
    assert client.post("/api/ws/ticket", headers=page).status_code == 401
    with pytest.raises(WebSocketDisconnect), \
            client.websocket_connect(f"ws://{proxied['host']}/ws", headers=page):
        pytest.fail("socket connected without a key")
    # With the pairing key the dashboard, the ticket and the live socket work.
    keyed = {**page, "x-agenticledger-api-key": key}
    assert client.get("/api/sessions", headers=keyed).status_code == 200
    assert client.get("/api/whoami", headers=keyed).json()["source"] == "pairing-key"
    ticket = client.post("/api/ws/ticket", headers=keyed)
    assert ticket.status_code == 200
    with client.websocket_connect(f"ws://{proxied['host']}/ws?ticket={ticket.json()['ticket']}",
                                  headers=page):
        pass
    # A page on another site is still refused, key or no key.
    evil = {**proxied, "origin": "https://evil.example", "x-agenticledger-api-key": key}
    assert client.post("/api/stop", headers=evil).status_code == 403
    assert not client.app.state.calls_stopped


def test_key_mode_live_socket_works_behind_an_https_reverse_proxy(proxy, monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    master = {"x-agenticledger-api-key": "master-key"}
    for proxied in (PROXIED, {"host": PUBLIC}):
        ticket = client.post("/api/ws/ticket", headers={**proxied, **PAGE, **master}).json()["ticket"]
        with client.websocket_connect(f"ws://{PUBLIC}/ws?ticket={ticket}", headers={**proxied, **PAGE}):
            pass
        # A page on another site has no ticket and cannot buy one: the
        # ticket endpoint needs the key, which a browser will not attach
        # for it. Its socket is refused.
        with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(
                f"ws://{PUBLIC}/ws", headers={**proxied, "origin": "https://evil.example"}):
            pytest.fail("cross-origin socket connected")
        assert closed.value.code == 1008


def test_configured_public_url_is_one_of_the_ledgers_own_sites(proxy, tmp_path):
    """A proxy that rewrites Host and forwards nothing still works once the
    operator has said where the dashboard lives."""
    from agenticledger.proxy.oidc import OIDCConfig

    client = proxy(oidc_config=OIDCConfig(public_url=f"https://{PUBLIC}/"))
    key = _pairing_key(tmp_path)
    rewritten = {"host": "ledger-backend:8000", "x-forwarded-for": "203.0.113.9",
                 "x-agenticledger-api-key": key}
    assert client.get("/api/sessions", headers={**rewritten, **PAGE}).status_code == 200
    assert client.get("/api/sessions", headers={
        **rewritten, "origin": "https://evil.example"}).status_code == 403


# ── A ledger that listens on this machine only hands out no dead link ────────

def test_pairing_on_a_loopback_bind_says_how_to_open_it(proxy):
    client = proxy(listen_host="127.0.0.1")
    assert client.get("/health").json()["local_only"] is True
    info = client.get("/api/share").json()
    assert info["wifi_url"] is None and info["keyed"] is True
    assert "listening on this machine only" in info["local_only"]
    assert "agenticledger config set proxy.host 0.0.0.0" in info["local_only"]
    assert "#key=" not in json.dumps(info)
    assert client.get("/api/share/qr.svg").status_code == 404


def test_pairing_on_a_network_bind_gives_the_link(proxy, tmp_path, monkeypatch):
    from agenticledger import service

    monkeypatch.setattr(service, "_lan_ip", lambda: "192.168.1.5")
    client = proxy(listen_host="0.0.0.0")
    assert client.get("/health").json()["local_only"] is False
    info = client.get("/api/share").json()
    assert info["local_only"] is None
    assert info["wifi_url"].endswith(f"/app#key={_pairing_key(tmp_path)}")
    # Embedded with no launcher: the bind is unknown and nothing is claimed.
    embedded = proxy()
    assert "local_only" not in embedded.get("/health").json()
    assert embedded.get("/api/share").json()["wifi_url"]


def test_settings_let_the_listening_address_be_changed(proxy, monkeypatch):
    """The breaking default must be changeable from the Settings page, not
    only from a terminal."""
    monkeypatch.delenv("AGENTICLEDGER_HOST", raising=False)
    for host, shown in (("127.0.0.1", "127.0.0.1 (this machine only)"),
                        ("0.0.0.0", "0.0.0.0 (open to the network)")):
        rows = proxy(listen_host=host).get("/api/settings").json()["rows"]
        row = next(r for r in rows if r["label"] == "listening on")
        assert row["value"] == shown
        assert row["config_key"] == "proxy.host"
        assert row["choices"] == ["127.0.0.1", "0.0.0.0"]


def test_settings_refuse_a_listening_address_the_page_does_not_offer(proxy, monkeypatch, tmp_path):
    """A ledger that cannot bind does not come back from Restart now, and
    then the dashboard that could fix it is gone."""
    monkeypatch.delenv("AGENTICLEDGER_HOST", raising=False)
    from agenticledger import config
    monkeypatch.setattr(config, "loaded_path", tmp_path / "config.toml")
    client = proxy(listen_host="127.0.0.1")
    for bad in ("10.255.255.1", "not-an-address", "localhost"):
        refused = client.put("/api/config", json={"key": "proxy.host", "value": bad})
        assert refused.status_code == 400 and "127.0.0.1, 0.0.0.0" in refused.text
    assert not (tmp_path / "config.toml").exists()


def test_the_listening_row_is_information_only_when_the_bind_is_unknown(proxy, monkeypatch):
    monkeypatch.delenv("AGENTICLEDGER_HOST", raising=False)
    rows = proxy().get("/api/settings").json()["rows"]
    row = next(r for r in rows if r["label"] == "listening on")
    assert row["value"] == "set by the program that started this ledger"
    assert row["config_key"] is None and row["choices"] is None


@pytest.mark.parametrize("local_only", [True, False])
def test_share_wifi_prints_no_dead_link(local_only, tmp_path, monkeypatch, capsys):
    from agenticledger import service

    monkeypatch.delenv("AGENTICLEDGER_API_KEY", raising=False)
    monkeypatch.setattr(service, "STATE_DIR", tmp_path)
    monkeypatch.setattr(service, "PID_FILE", tmp_path / "proxy.pid")
    (tmp_path / "pairing.key").write_text("agl_test-pairing-key\n")
    monkeypatch.setattr(service, "_read_pid", lambda: 1)
    monkeypatch.setattr(service, "_alive", lambda pid: True)
    monkeypatch.setattr(service, "effective_port", lambda: 8000)
    monkeypatch.setattr(service, "_lan_ip", lambda: "192.168.1.5")
    monkeypatch.setattr(service, "_print_qr", lambda url: None)
    monkeypatch.setattr(service, "_health", lambda port: {"status": "ok", "local_only": local_only})

    code = service.share(wifi=True)
    out = capsys.readouterr().out
    if local_only:
        assert code == 1
        assert "192.168.1.5" not in out and "agl_test-pairing-key" not in out
        assert "listening on this machine only" in out
        assert "agenticledger config set proxy.host 0.0.0.0" in out
        assert "agenticledger stop && agenticledger start" in out
    else:
        assert code == 0
        assert "http://192.168.1.5:8000/app#key=agl_test-pairing-key" in out


@pytest.mark.parametrize("setting, line", [
    (None, "listening on this machine only (127.0.0.1:8000)"),
    ("0.0.0.0", "listening on 0.0.0.0:8000, reachable from other machines"),
])
def test_startup_says_where_it_is_listening(setting, line, monkeypatch, capsys):
    import runpy
    from unittest.mock import Mock

    import uvicorn

    from agenticledger.proxy import cluster, listeners

    monkeypatch.delenv("AGENTICLEDGER_HOST", raising=False)
    monkeypatch.delenv("AGENTICLEDGER_PORT", raising=False)
    monkeypatch.delenv("AGENTICLEDGER_TLS", raising=False)
    if setting:
        monkeypatch.setenv("AGENTICLEDGER_HOST", setting)
    monkeypatch.setattr(uvicorn, "run", Mock())
    monkeypatch.setattr(listeners, "install_log_filters", lambda: None)
    monkeypatch.setattr(cluster, "serve", Mock())
    runpy.run_module("agenticledger.proxy.__main__", run_name="__main__")
    err = capsys.readouterr().err
    assert line in err
    assert ("agenticledger config set proxy.host 0.0.0.0" in err) is (setting is None)
    assert cluster.serve.call_args.kwargs["listen_host"] == (setting or "127.0.0.1")


def test_start_reports_where_the_service_listens(tmp_path, monkeypatch, capsys):
    """`agenticledger start` is what a person reads: the proxy's own
    startup line goes to the log file."""
    import subprocess

    from agenticledger import service

    monkeypatch.setattr(service, "STATE_DIR", tmp_path)
    for name in ("PID_FILE", "LOG_FILE", "CONFIG_STATE_FILE"):
        monkeypatch.setattr(service, name, tmp_path / name.lower())
    monkeypatch.setattr(service, "_read_pid", lambda: None)
    monkeypatch.setattr(service, "_record_loaded_config", lambda: None)
    monkeypatch.setattr(service, "_child_env", lambda: {"AGENTICLEDGER_DSN": "sqlite:////x/y.db"})
    monkeypatch.setattr(service.time, "sleep", lambda s: None)

    class Child:
        pid = 4242

        def poll(self):
            return None

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: Child())
    monkeypatch.setattr(service, "_health", lambda port: {"version": "1", "local_only": True})
    assert service.start() == 0
    out = capsys.readouterr().out
    assert "listening: this machine only" in out
    assert "agenticledger config set proxy.host 0.0.0.0" in out
    monkeypatch.setattr(service, "_health", lambda port: {"version": "1", "local_only": False})
    assert service.start() == 0
    assert "listening: open to the network" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_network_peer_cannot_use_server_aws_identity(guarded_app, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATESTKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    app, key = guarded_app
    transport = ASGITransport(app=app, client=("192.0.2.1", 9))
    async with app.router.lifespan_context(app), AsyncClient(transport=transport, base_url="http://localhost") as remote:
        for suffix in ("invoke", "invoke-with-response-stream", "converse", "converse-stream"):
            response = await remote.post(f"/model/example/{suffix}", json={},
                                         headers={"x-agenticledger-api-key": key,
                                                  "x-forwarded-for": "127.0.0.1"})
            assert response.status_code == 403


# ── Forwarding headers narrow local trust ────────────────────────────────────

@pytest.mark.parametrize("forwarding", [
    {"forwarded": "for=203.0.113.9"},
    {"forwarded": "for=127.0.0.1"},          # only a proxy adds it at all
    {"x-real-ip": "203.0.113.9"},
    {"cf-connecting-ip": "203.0.113.9"},
    {"x-forwarded-for": "203.0.113.9"},
    {"x-forwarded-for": "127.0.0.1, 203.0.113.9"},
    {"x-forwarded-for": "127.0.0.1,"},        # an empty hop hides someone
], ids=["forwarded", "forwarded-local", "x-real-ip", "cf-connecting-ip", "xff", "xff-chain", "xff-empty-hop"])
def test_a_forwarding_header_makes_a_loopback_caller_remote(proxy, tmp_path, forwarding):
    client = proxy()
    key = _pairing_key(tmp_path)
    assert client.get("/api/sessions", headers=forwarding).status_code == 401
    share = client.get("/api/share", headers=forwarding)
    assert share.status_code == 401 and key not in share.text
    assert client.post("/api/stop", headers=forwarding).status_code == 401
    assert client.get("/api/sessions", headers={**forwarding, "x-agenticledger-api-key": key}).status_code == 200
    # A header that only names this machine changes nothing.
    assert client.get("/api/sessions", headers={"x-forwarded-for": "127.0.0.1"}).status_code == 200


def test_two_host_headers_or_two_origins_are_not_trusted(proxy):
    client = proxy()
    doubled = [("host", "localhost:8000"), ("host", REBOUND)]
    assert client.get("/api/sessions", headers=doubled).status_code == 401
    origins = [("origin", "http://localhost"), ("origin", "https://evil.example")]
    assert client.get("/api/sessions", headers=origins).status_code == 403


def test_forwarded_proto_decides_which_port_is_the_default(proxy, tmp_path):
    """A proxy that keeps the port in Host (ledger.example:443) and says the
    visitor used https: the page at https://ledger.example is the same site."""
    client = proxy()
    key = {"x-agenticledger-api-key": _pairing_key(tmp_path)}
    proxied = {"host": f"{PUBLIC}:443", "x-forwarded-for": "203.0.113.9", **PAGE, **key}
    assert client.get("/api/sessions", headers={**proxied, "x-forwarded-proto": "https"}).status_code == 200
    assert client.get("/api/sessions", headers=proxied).status_code == 403


def test_key_mode_socket_with_a_ticket_survives_a_proxy_that_rewrites_host(proxy, monkeypatch, caplog):
    """nginx proxy_pass without `proxy_set_header Host` hands the ledger its
    own backend name. The HTTP API worked with the key, the live socket was
    closed without a word. A ticket bought with the key is proof enough."""
    from starlette.websockets import WebSocketDisconnect

    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    rewritten = {"host": "127.0.0.1:8000", "origin": f"https://{PUBLIC}"}
    ticket = client.post("/api/ws/ticket", headers={
        **rewritten, "x-agenticledger-api-key": "master-key"}).json()["ticket"]
    with client.websocket_connect(f"/ws?ticket={ticket}", headers=rewritten):
        pass
    assert caplog.text == ""
    # Without a ticket the page's address still has to match, and the log says why.
    for _ in range(2):
        with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(
                "/ws", headers={**rewritten, "x-agenticledger-api-key": "master-key"}):
            pytest.fail("cross-origin socket connected")
        assert closed.value.code == 1008
    assert caplog.text.count("Live updates refused") == 1
    assert f"https://{PUBLIC}" in caplog.text and "127.0.0.1:8000" in caplog.text
    assert "AGENTICLEDGER_PUBLIC_URL" in caplog.text


def test_public_url_alone_makes_the_dashboard_address_the_ledgers_own(proxy, tmp_path):
    """AGENTICLEDGER_PUBLIC_URL reaches the ledger with or without sign-in
    configured; the advice in the refusal log has to work either way."""
    from agenticledger.proxy.notify import NotifyConfig

    client = proxy(notify_config=NotifyConfig(public_url=f"https://{PUBLIC}"))
    rewritten = {"host": "ledger-backend:8000", "x-forwarded-for": "203.0.113.9",
                 "x-agenticledger-api-key": _pairing_key(tmp_path)}
    assert client.get("/api/sessions", headers={**rewritten, **PAGE}).status_code == 200


def test_keyless_sign_in_cookie_and_open_sockets_still_need_the_ledgers_own_page(proxy):
    from starlette.websockets import WebSocketDisconnect

    client = proxy()
    own = {"origin": "http://localhost", "sec-fetch-site": "same-origin"}
    ticket = client.post("/api/ws/ticket", headers=own).json()["ticket"]
    with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(
            f"/ws?ticket={ticket}", headers={"origin": "https://evil.example"}):
        pytest.fail("cross-origin socket connected")
    assert closed.value.code == 1008


# ── Programs that are not web pages ──────────────────────────────────────────

@pytest.mark.parametrize("origin", ["vscode-webview://abc", "chrome-extension://abcdef",
                                    "moz-extension://1-2-3", "tauri://localhost", "app://obsidian.md"])
def test_an_extension_or_desktop_webview_can_use_a_keyless_local_model(proxy, origin):
    client = proxy(handler=lambda r: httpx2.Response(200, json=openai_response()))
    headers = {"origin": origin, "sec-fetch-site": "cross-site"}
    assert client.post("/v1/chat/completions", json=CHAT, headers=headers).status_code == 200
    assert client.post("/v1/hooks/claude-code", json=HOOK, headers=headers).status_code == 200
    # The dashboard itself stays closed to it: that needs the ledger's own page.
    assert client.post("/api/stop", headers=headers).status_code == 403


@pytest.mark.parametrize("origin", ["http://localhost:3000", "https://evil.example", "null"])
def test_a_web_page_on_another_site_still_cannot_write_without_a_key(proxy, origin):
    client = proxy(handler=lambda r: httpx2.Response(200, json=openai_response()))
    assert client.post("/v1/chat/completions", json=CHAT, headers={"origin": origin}).status_code == 403
    assert client.upstream.requests == []


# ── The pairing text names the right ledger ──────────────────────────────────

def test_pairing_text_for_a_named_instance_names_that_instance(proxy, monkeypatch):
    from agenticledger import service

    monkeypatch.setenv("AGENTICLEDGER_INSTANCE", "demo")
    client = proxy(listen_host="127.0.0.1")
    text = client.get("/api/share").json()["local_only"]
    assert "agenticledger stop --name demo && agenticledger start --name demo" in text
    assert "agenticledger share --name demo" in text
    assert "agenticledger stop && agenticledger start" not in text
    # The CLI knows the name it was given.
    monkeypatch.delenv("AGENTICLEDGER_INSTANCE")
    monkeypatch.setattr(service, "INSTANCE", "side")
    assert "agenticledger stop --name side && agenticledger start --name side" in service.local_only_note()
    monkeypatch.setattr(service, "INSTANCE", None)
    assert "agenticledger stop && agenticledger start`" in service.local_only_note()
    assert "`agenticledger share`" in service.local_only_note()


@pytest.mark.parametrize("workspace,local_only,noted", [
    ("/home/node/work", True, True), ("/home/node/work", False, False), ("/Users/me/work", True, False)])
def test_connect_openclaw_warns_a_container_about_a_local_only_ledger(
        tmp_path, monkeypatch, capsys, workspace, local_only, noted):
    from pathlib import Path

    from agenticledger import connect, service

    home = Path.home() / ".openclaw"
    home.mkdir()
    (home / "openclaw.json").write_text(json.dumps({"agents": {"defaults": {"workspace": workspace}}}))
    monkeypatch.setattr(service, "_health", lambda port: {"local_only": local_only})
    assert connect._connect_openclaw("8000") == 0
    out = capsys.readouterr().out
    assert ("listening on this machine only" in out) is noted
    assert ("agenticledger config set proxy.host 0.0.0.0" in out) is noted
