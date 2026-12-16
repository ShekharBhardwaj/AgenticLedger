"""Tests for scoped, role-based API tokens (auth.py + store token CRUD + endpoints).

Auth is enforced only when AGENTICLEDGER_API_KEY is set. The master key grants admin
and bootstraps token creation; tokens grant their own role (viewer < editor < admin).
"""

import time

import httpx2 as httpx
import pytest
from starlette.websockets import WebSocketDisconnect

from agenticledger.proxy.app import _token_is_valid
from agenticledger.proxy.auth import (
    ROLE_ADMIN,
    ROLE_EDITOR,
    ROLE_VIEWER,
    TOKEN_PREFIX,
    generate_token,
    hash_token,
    role_satisfies,
    valid_role,
)

from .conftest import openai_response

MASTER = {"x-agenticledger-api-key": "master-key"}


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _mint(client, name: str, role: str) -> str:
    """Create a token via the admin API and return the raw secret."""
    resp = client.post("/api/tokens", json={"name": name, "role": role}, headers=MASTER)
    assert resp.status_code == 201, resp.text
    return resp.json()["token"]


# ── auth.py units ─────────────────────────────────────────────────────────────

def test_role_hierarchy():
    assert role_satisfies(ROLE_ADMIN, ROLE_VIEWER)
    assert role_satisfies(ROLE_EDITOR, ROLE_VIEWER)
    assert role_satisfies(ROLE_VIEWER, ROLE_VIEWER)
    assert not role_satisfies(ROLE_VIEWER, ROLE_EDITOR)
    assert not role_satisfies(ROLE_EDITOR, ROLE_ADMIN)
    assert not role_satisfies(None, ROLE_VIEWER)
    assert not role_satisfies("bogus", ROLE_VIEWER)


def test_valid_role():
    assert valid_role(ROLE_VIEWER) and valid_role(ROLE_ADMIN)
    assert not valid_role("root")


def test_token_generation_is_unique_prefixed_and_hashed():
    raw1, h1 = generate_token()
    raw2, h2 = generate_token()
    assert raw1.startswith(TOKEN_PREFIX) and raw1 != raw2
    assert h1 != h2
    assert hash_token(raw1) == h1 and len(h1) == 64  # sha256 hex


def test_token_validity_logic():
    assert _token_is_valid({"role": "viewer", "expires_at": None, "revoked_at": None})
    assert not _token_is_valid({"role": "viewer", "expires_at": time.time() - 1, "revoked_at": None})
    assert not _token_is_valid({"role": "viewer", "expires_at": None, "revoked_at": 123.0})
    assert not _token_is_valid({"role": "bogus", "expires_at": None, "revoked_at": None})


# ── Store token CRUD ──────────────────────────────────────────────────────────

async def test_store_token_crud(store):
    raw, token_hash = generate_token()
    await store.create_token("t1", "ci", token_hash, "viewer", time.time(), None)

    row = await store.get_token_by_hash(token_hash)
    assert row["token_id"] == "t1" and row["role"] == "viewer" and row["revoked_at"] is None

    listed = await store.list_tokens()
    assert len(listed) == 1
    assert "token_hash" not in listed[0]  # never expose the hash

    assert await store.revoke_token("t1", time.time()) == 1
    assert (await store.get_token_by_hash(token_hash))["revoked_at"] is not None
    assert await store.revoke_token("t1", time.time()) == 0  # already revoked → no-op
    assert await store.get_token_by_hash("does-not-exist") is None


# ── Endpoint enforcement (auth enabled via master key) ────────────────────────

def test_master_key_grants_admin(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    assert client.get("/api/sessions", headers=MASTER).status_code == 200
    assert client.get("/api/tokens", headers=MASTER).status_code == 200  # admin-only route


def test_no_or_invalid_credential_is_401(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    assert client.get("/api/sessions").status_code == 401
    assert client.get("/api/sessions", headers=_bearer("agl_not-a-real-token")).status_code == 401


def test_viewer_token_can_read_but_not_delete_or_manage(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))
    viewer = _mint(client, "reader", ROLE_VIEWER)

    assert client.get("/api/sessions", headers=_bearer(viewer)).status_code == 200
    # cannot delete (needs editor)
    denied = client.delete("/api/sessions/whatever", headers=_bearer(viewer))
    assert denied.status_code == 403
    # cannot manage tokens (needs admin)
    assert client.get("/api/tokens", headers=_bearer(viewer)).status_code == 403
    assert client.post("/api/tokens", json={"name": "x", "role": "viewer"},
                       headers=_bearer(viewer)).status_code == 403


def test_editor_token_can_delete(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))
    editor = _mint(client, "ed", ROLE_EDITOR)

    # Capture a call so there's a session to delete.
    client.post("/v1/chat/completions",
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                headers={"x-agenticledger-session-id": "s-del"})
    resp = client.delete("/api/sessions/s-del", headers=_bearer(editor))
    assert resp.status_code == 200
    assert resp.json()["deleted"] == 1


def test_token_is_shown_once_and_secrets_never_listed(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    created = client.post("/api/tokens", json={"name": "svc", "role": "viewer"}, headers=MASTER).json()
    assert created["token"].startswith(TOKEN_PREFIX)

    listed = client.get("/api/tokens", headers=MASTER).json()
    row = next(t for t in listed if t["token_id"] == created["token_id"])
    assert "token" not in row and "token_hash" not in row
    assert row["role"] == "viewer" and row["name"] == "svc"


def test_revoked_token_is_rejected(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    created = client.post("/api/tokens", json={"name": "tmp", "role": "viewer"}, headers=MASTER).json()
    token, token_id = created["token"], created["token_id"]

    assert client.get("/api/sessions", headers=_bearer(token)).status_code == 200
    revoked = client.delete(f"/api/tokens/{token_id}", headers=MASTER)
    assert revoked.status_code == 200
    assert client.get("/api/sessions", headers=_bearer(token)).status_code == 401


def test_create_token_validates_input(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    assert client.post("/api/tokens", json={"role": "viewer"}, headers=MASTER).status_code == 400  # no name
    assert client.post("/api/tokens", json={"name": "x", "role": "root"},
                       headers=MASTER).status_code == 400  # bad role


def test_token_via_x_header_and_never_the_url(proxy, monkeypatch):
    """Tokens can be presented as x-agenticledger-token, not only Bearer.
    A key in the query string is refused with a 401 that says why (0.15:
    URLs land in logs and browser history)."""
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    viewer = _mint(client, "q", ROLE_VIEWER)
    assert client.get("/api/sessions", headers={"x-agenticledger-token": viewer}).status_code == 200
    for url in (f"/api/sessions?token={viewer}", "/api/sessions?api_key=master-key"):
        refused = client.get(url)
        assert refused.status_code == 401, url
        assert "Keys in the URL are not accepted" in refused.json()["detail"]


def test_endpoints_open_when_auth_disabled(proxy):
    """With no master key, access is open (dev UX) — documents the default."""
    client = proxy()
    assert client.get("/api/sessions").status_code == 200
    # token management is reachable too (but tokens are not enforced while auth is off)
    assert client.get("/api/tokens").status_code == 200


# ── WebSocket auth (/ws) ──────────────────────────────────────────────────────

def test_ws_open_when_auth_disabled(proxy):
    """With no master key, the live-events socket is open (dev UX)."""
    client = proxy()
    with client.websocket_connect("/ws"):
        pass


def test_ws_rejects_missing_or_invalid_credential(proxy, monkeypatch):
    """When auth is enabled, unauthenticated connects are closed with 1008,
    and so is any connect that puts a key in the URL, right or wrong."""
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    for url in ("/ws", "/ws?api_key=wrong", "/ws?token=agl_not-a-real-token",
                "/ws?api_key=master-key", "/ws?ticket=not-a-ticket"):
        with pytest.raises(WebSocketDisconnect) as exc, client.websocket_connect(url):
            pass
        assert exc.value.code == 1008, url


def _ticket(client, headers):
    resp = client.post("/api/ws/ticket", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["expires_in"] == 60
    return body["ticket"]


def test_ws_accepts_a_ticket_or_a_bearer_header(proxy, monkeypatch):
    """The dashboard mints a ticket over a header and hands only the
    ticket to the socket; non-browser clients can still send Bearer."""
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    viewer = _mint(client, "ws-viewer", ROLE_VIEWER)
    with client.websocket_connect(f"/ws?ticket={_ticket(client, MASTER)}"):
        pass
    with client.websocket_connect(f"/ws?ticket={_ticket(client, _bearer(viewer))}"):
        pass
    with client.websocket_connect("/ws", headers=_bearer(viewer)):
        pass
    # Minting needs a credential of its own.
    assert client.post("/api/ws/ticket").status_code == 401


def test_ws_ticket_is_single_use_and_expires(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    ticket = _ticket(client, MASTER)
    with client.websocket_connect(f"/ws?ticket={ticket}"):
        pass
    with pytest.raises(WebSocketDisconnect) as exc, client.websocket_connect(f"/ws?ticket={ticket}"):
        pass
    assert exc.value.code == 1008
    # A minute later an unused ticket is worthless too.
    ticket = _ticket(client, MASTER)
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 61)
    with pytest.raises(WebSocketDisconnect) as exc, client.websocket_connect(f"/ws?ticket={ticket}"):
        pass
    assert exc.value.code == 1008


def test_ws_authenticated_client_receives_call_events(proxy, monkeypatch):
    """An authenticated socket still gets the live call broadcast."""
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))
    with client.websocket_connect(f"/ws?ticket={_ticket(client, MASTER)}") as ws:
        client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"x-agenticledger-session-id": "s-ws"})
        event = ws.receive_json()
    assert event["type"] == "call"
    assert event["session_id"] == "s-ws"


# ── /api/whoami — "what is this key?" ────────────────────────────────────────

def test_whoami_open_server(proxy):
    """No key configured: whoami says so instead of pretending auth exists."""
    body = proxy().get("/api/whoami").json()
    assert body["auth"] is False and body["dashboard"] is True


def test_whoami_identifies_master_and_tokens(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    body = client.get("/api/whoami", headers=MASTER).json()
    assert (body["role"], body["source"], body["team"]) == (ROLE_ADMIN, "master", None)

    viewer = _mint(client, "ops-viewer", ROLE_VIEWER)
    body = client.get("/api/whoami", headers=_bearer(viewer)).json()
    assert (body["name"], body["role"], body["dashboard"]) == ("ops-viewer", ROLE_VIEWER, True)

    assert client.get("/api/whoami").status_code == 401
    assert client.get("/api/whoami", headers=_bearer("agl_bogus")).status_code == 401


def test_whoami_names_the_team_card(proxy, monkeypatch):
    """A team card pasted into the dashboard gets named, not a bare 401."""
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    resp = client.post("/api/tokens", json={"name": "team-rocket", "role": "ingest"},
                       headers=MASTER)
    card = resp.json()["token"]
    body = client.get("/api/whoami", headers={"x-agenticledger-api-key": card}).json()
    assert body["team"] == "team-rocket" and body["dashboard"] is False
    # ...but it still cannot read the ledger.
    assert client.get("/api/sessions", headers=_bearer(card)).status_code == 403


def test_dashboard_header_carries_minted_tokens(proxy, monkeypatch):
    """The SPA's ⚿ field sends x-agenticledger-api-key; a minted token pasted
    there must work — the server sorts out what the key is."""
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    viewer = _mint(client, "pasted-into-dashboard", ROLE_VIEWER)
    resp = client.get("/api/sessions", headers={"x-agenticledger-api-key": viewer})
    assert resp.status_code == 200


def test_dashboard_shell_public_but_data_locked(proxy, monkeypatch):
    """Issue #31: the page with the ⚿ key panel must load WITHOUT a key —
    otherwise a fresh browser can never enter one. The shells carry no
    ledger data; every /api endpoint stays individually locked."""
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    for path in ("/", "/app"):
        resp = client.get(path)
        assert resp.status_code in (200, 404), path  # 404 = SPA not built
        assert resp.status_code != 401, path
    assert client.get("/api/sessions").status_code == 401
    assert client.get("/api/reports").status_code == 401


def test_any_key_works_through_any_header(proxy, monkeypatch):
    """Master key on the token header and minted tokens on the api-key
    header: every header channel accepts every kind of key."""
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    assert client.get("/api/sessions",
                      headers={"x-agenticledger-token": "master-key"}).status_code == 200
    viewer = _mint(client, "channel-swap", ROLE_VIEWER)
    assert client.get("/api/sessions",
                      headers={"x-agenticledger-api-key": viewer}).status_code == 200
    with client.websocket_connect("/ws", headers={"x-agenticledger-token": "master-key"}):
        pass  # handshake accepted


def test_ingest_only_token_cannot_open_live_read_socket(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy()
    token = _mint(client, "capture", "ingest")
    with pytest.raises(WebSocketDisconnect) as exc, client.websocket_connect("/ws", headers=_bearer(token)):
        pytest.fail("ingest role must not read live events")
    assert exc.value.code == 1008
