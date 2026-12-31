"""Connecting a tool client by signing in, instead of pasting a credential.

A client such as Claude Code that reaches the tool gateway without a credential is told where to
send its person. They sign in to the ledger as they always do, see which program is asking and as
which agent, and allow it. The client then gets an ordinary agent credential in their name: it is
listed with the others, checked at every call, and ends when it is ended or when they leave.

This is OAuth 2.1 as MCP asks for it (RFC 9728, 8414, 7591, 7636, 8707), for programs on the
person's own computer only: an answer is never sent to any address but this very machine.
"""
import base64
import hashlib
import html
import json
import secrets
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .auth import hash_token

GATEWAY = "/agents/mcp"
DAYS = 30
MOST_WAITING = 1000
_HOSTS = ("localhost", "127.0.0.1", "[::1]")
_PRIVATE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_PAGE = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
         "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}


def signed_in(card):
    """The program a credential was allowed for by signing in, or None for one an administrator issued."""
    try:
        kept = json.loads(card.get("entitlements") or "{}")
    except ValueError:
        return None
    return kept.get("signed_in") if isinstance(kept, dict) else None


def agents_for(settings, person):
    """The agents a person may connect as, by the settings in force."""
    names = {(person.get("email") or person.get("name") or "").lower()}
    if person.get("role"):
        names |= {"group:" + str(g).lower() for g in person.get("groups") or ()} | {"*"}
    return [agent for agent, people in sorted(settings.people.items()) if names & people]


def still_allowed(settings, card):
    """The same question for a credential in use. A name taken out of the settings ends it at once."""
    try:
        groups = json.loads(card.get("person_groups") or "[]")
    except ValueError:
        groups = []
    return card["name"] in agents_for(settings, {"email": card.get("person_email"), "name": card.get("person_name"),
                                                 "groups": groups, "role": "any"})


def _own_machine(address):
    """A redirect to a port on the person's own computer, without its port (RFC 8252 lets that vary)."""
    try:
        parts = urlsplit(address)
        port = parts.port
    except (ValueError, AttributeError, TypeError):
        return None
    if (not address.isascii() or not address.isprintable() or "\\" in address or parts.scheme != "http"
            or parts.username is not None or parts.password is not None or parts.fragment):
        return None
    host = next((h for h in _HOSTS if parts.netloc in (h, f"{h}:{port}")), None)
    return (host, parts.path, parts.query) if host else None


def _client(client_id):
    """What a client said when it registered. Its ID holds that, so nothing is stored for a stranger."""
    try:
        said = json.loads(base64.urlsafe_b64decode(client_id + "=" * (-len(client_id) % 4)))
        name, places = said["n"], said["r"]
        if isinstance(name, str) and isinstance(places, list) and places and all(map(_own_machine, places)):
            return name, places
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def install(app, gateway, *, signed_in_person, same_origin, public_base, audit, ways):
    asked, codes = {}, {}       # what waits for the person, and what waits for the program

    def on():
        return gateway.enabled and any(gateway.people.values())

    def tidy(held, seconds):
        now = time.time()
        for key in [k for k, v in held.items() if now - v["at"] > seconds]:
            del held[key]
        if len(held) >= MOST_WAITING:
            raise HTTPException(503, "Too many sign-ins are under way. Try again in a few minutes.")

    def challenge(request, stale=False):
        """The header that tells a client where to sign its person in."""
        if not on():
            return None
        path = request.url.path if request.url.path.startswith(GATEWAY) else GATEWAY
        return {"WWW-Authenticate": f'Bearer resource_metadata="{public_base(request)}/.well-known/oauth-protected-resource{path}"'
                + (', error="invalid_token"' if stale else "")}

    def only_when_on():
        if not on():
            raise HTTPException(404, "Signing in to the tool gateway is not set up here.")

    @app.get("/.well-known/oauth-protected-resource")
    @app.get("/.well-known/oauth-protected-resource/{path:path}")
    async def resource(request: Request, path: str = ""):
        only_when_on()
        if path and not ("/" + path == GATEWAY or ("/" + path).startswith(GATEWAY + "/")):
            raise HTTPException(404, "There is nothing to sign in to at that address.")
        base = public_base(request)
        return JSONResponse({"resource": base + ("/" + path if path else GATEWAY), "authorization_servers": [base],
                             "bearer_methods_supported": ["header"], "resource_name": "Agentic Ledger tool gateway"})

    @app.get("/.well-known/oauth-authorization-server")
    async def server(request: Request):
        only_when_on()
        base = public_base(request)
        return JSONResponse({
            "issuer": base, "authorization_endpoint": base + "/oauth/authorize", "token_endpoint": base + "/oauth/token",
            "registration_endpoint": base + "/oauth/register", "response_types_supported": ["code"],
            "response_modes_supported": ["query"], "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "authorization_response_iss_parameter_supported": True})

    def wrong(code, text, status=400):
        return JSONResponse({"error": code, "error_description": text}, status_code=status, headers=_PRIVATE)

    async def small(request):
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 16 * 1024:
                raise HTTPException(413, "Request too large.")
        return bytes(data)

    async def form(request):
        try:
            fields = parse_qs((await small(request)).decode(), keep_blank_values=True, max_num_fields=20)
        except ValueError:
            return {}
        return {k: v[0] for k, v in fields.items() if len(v) == 1}

    @app.post("/oauth/register")
    async def register(request: Request):
        only_when_on()
        try:
            data = json.loads(await small(request))
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return wrong("invalid_client_metadata", "Expected a JSON object.")
        places, name = data.get("redirect_uris"), data.get("client_name") or "A program"
        if (not isinstance(places, list) or not 1 <= len(places) <= 10
                or not all(isinstance(p, str) and len(p) <= 300 and _own_machine(p) for p in places)):
            return wrong("invalid_redirect_uri", "Only programs on the person's own computer can connect: "
                                                 "redirect_uris must be http addresses on localhost.")
        if not isinstance(name, str) or not name.isprintable() or len(name) > 80:
            return wrong("invalid_client_metadata", "client_name is a short name.")
        client_id = base64.urlsafe_b64encode(json.dumps({"n": name, "r": places}, separators=(",", ":")).encode()).rstrip(b"=")
        return JSONResponse({"client_id": client_id.decode(), "client_id_issued_at": int(time.time()), "client_name": name,
                             "redirect_uris": places, "grant_types": ["authorization_code"], "response_types": ["code"],
                             "token_endpoint_auth_method": "none"}, status_code=201, headers=_PRIVATE)

    def page(title, body, status=200):
        return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title><style>:root{{color-scheme:light dark}}body{{font:16px/1.5 system-ui;margin:12vh auto;max-width:460px;padding:0 20px}}
h1{{font-size:22px}}label{{display:block;margin:8px 0}}button,a.way{{display:inline-block;font:inherit;padding:8px 16px;margin:8px 8px 0 0}}</style>
<h1>{title}</h1>{body}</html>""", status_code=status, headers=_PAGE)

    def target(request, address):
        """The gateway address a client means, when it names one."""
        base = public_base(request) + GATEWAY
        return address is None or address.rstrip("/") == base or address.startswith(base + "/")

    @app.get("/oauth/authorize")
    async def authorize(request: Request):
        only_when_on()
        q = request.query_params
        known, place = _client(q.get("client_id") or ""), q.get("redirect_uri") or ""
        # Until these two hold, nothing is sent back to the address: it may not be the client's.
        if known is None or _own_machine(place) not in [_own_machine(p) for p in known[1]]:
            return page("This request is not valid", "<p>The program that sent you here did not say properly where it runs. "
                                                     "Start again from the program.</p>", 400)
        state, base = q.get("state"), public_base(request)

        def back(error, text):
            answer = {"error": error, "error_description": text, "iss": base, **({"state": state} if state else {})}
            return RedirectResponse(place + ("&" if "?" in place else "?") + urlencode(answer), status_code=302, headers=_PAGE)
        if q.get("response_type") != "code":
            return back("unsupported_response_type", "Use response_type=code.")
        proof = q.get("code_challenge") or ""
        if q.get("code_challenge_method") != "S256" or len(proof) != 43:
            return back("invalid_request", "Use PKCE with S256.")
        if not target(request, q.get("resource")):
            return back("invalid_target", "This ledger signs people in to its own tool gateway only.")
        who = await signed_in_person(request)
        if who is None:
            here = urlencode({"next": f"{request.url.path}?{request.url.query}"})
            links = "".join(f'<a class="way" href="{html.escape(address)}?{html.escape(here)}">Sign in with {html.escape(name)}</a>'
                            for name, address in ways)
            return page("Sign in first", (f"<p>Sign in, and you come back here.</p>{links}" if links else "") +
                        "<p>If you joined with an invite link, open this ledger's dashboard in this browser. If it asks for a "
                        "sign-in, ask an administrator for a new link. Then start again from the program.</p>", 401)
        person = await app.state.store.get_person(who.person_id)
        agents = agents_for(gateway, person)
        name = html.escape(known[0])
        if not agents:
            await audit(who, request, "agent_signin_refused", known[0], "no agent is open to this person")
            return page("Nothing to connect to", f"<p>{html.escape(who.name or '')} may not connect as any agent here. An "
                        "administrator can add you under <code>people</code> in the agent's settings.</p>", 403)
        tidy(asked, 600)
        ticket = secrets.token_urlsafe(24)
        asked[ticket] = {"at": time.time(), "person": who.person_id, "signin": who.signin_id, "agents": agents, "place": place,
                         "state": state, "proof": proof, "client": q["client_id"], "name": known[0]}
        choice = "".join(f'<label><input type="radio" name="agent" value="{a}"{" checked" if i == 0 else ""}> {a}</label>'
                         for i, a in enumerate(agents)) if len(agents) > 1 else (
                 f'<input type="hidden" name="agent" value="{agents[0]}"><p>It will act as the agent <b>{agents[0]}</b>.</p>')
        return page("Connect a program", f"""<p>A program on this computer that calls itself <b>{name}</b> wants to use the
tools of this ledger in your name, {html.escape(who.name or '')}. Allow it only if you just started this.</p>
<form method="post" action="/oauth/authorize"><input type="hidden" name="ticket" value="{ticket}">
{"<p>It will act as:</p>" if len(agents) > 1 else ""}{choice}<p>This lasts {DAYS} days. You can end it any time under People and keys.</p>
<button name="answer" value="allow">Allow</button><button name="answer" value="deny">Do not allow</button></form>""")

    @app.post("/oauth/authorize")
    async def decide(request: Request):
        only_when_on()
        if not same_origin(request):
            raise HTTPException(403, "Refused: this request did not come from the ledger's own page.")
        data, who = await form(request), await signed_in_person(request)
        held = asked.pop(data.get("ticket") or "", None)
        if held is None or time.time() - held["at"] > 600 or who is None or who.signin_id != held["signin"]:
            return page("This page has expired", "<p>Start again from the program.</p>", 400)
        answer = {"iss": public_base(request), **({"state": held["state"]} if held["state"] else {})}
        agent = data.get("agent")
        if data.get("answer") != "allow" or agent not in held["agents"]:
            answer["error"] = "access_denied"
        else:
            tidy(codes, 60)
            code = secrets.token_urlsafe(32)
            codes[code] = {**held, "at": time.time(), "agent": agent}
            answer["code"] = code
        place = held["place"]
        return RedirectResponse(place + ("&" if "?" in place else "?") + urlencode(answer), status_code=303, headers=_PAGE)

    @app.post("/oauth/token")
    async def token(request: Request):
        only_when_on()
        data = await form(request)
        if data.get("grant_type") != "authorization_code":
            return wrong("unsupported_grant_type", "Use authorization_code.")
        held = codes.pop(data.get("code") or "", None)      # whatever comes of it, a code is tried once
        said = base64.urlsafe_b64encode(hashlib.sha256(data.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
        if (held is None or time.time() - held["at"] > 60 or data.get("client_id") != held["client"]
                or data.get("redirect_uri") != held["place"] or not secrets.compare_digest(said, held["proof"])):
            return wrong("invalid_grant", "The code is unknown, used or expired. Sign in again.")
        if not target(request, data.get("resource")):
            return wrong("invalid_target", "This ledger signs people in to its own tool gateway only.")
        person = await app.state.store.get_person(held["person"])
        if person is None or person.get("removed_at") or held["agent"] not in agents_for(gateway, person):
            return wrong("invalid_grant", "This person may not connect as that agent any more.")
        now, raw, token_id = time.time(), gateway.prefix + secrets.token_urlsafe(32), str(uuid.uuid4())
        await audit(None, request, "agent_signin", held["agent"], f"{token_id} person={person['id']} program={held['name']}",
                    actor_source="sso", required=True)
        await app.state.store.create_token(token_id, held["agent"], hash_token(raw), "agent", now, now + DAYS * 86400,
                                           entitlements=json.dumps({"signed_in": held["name"]}), person_id=person["id"])
        return JSONResponse({"access_token": raw, "token_type": "Bearer", "expires_in": DAYS * 86400}, headers=_PRIVATE)

    return challenge
