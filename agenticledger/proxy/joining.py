"""Joining a ledger that has no company sign-in service behind it.

An administrator makes an invite: a link that works once, for a role and, if wanted, some
projects. Where Google or GitHub sign-in is set up, the person proves who they are there and the
invite says what they may do. Where neither is, the link itself signs them in, under the name the
administrator gave. The ledger keeps no password in either case.
"""
import json
import secrets
import time
import uuid
from urllib.parse import quote, urlencode

import httpx2 as httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .auth import ROLE_ADMIN, ROLE_EDITOR, ROLE_VIEWER, hash_token
from .oidc import (
    DEFAULT_IDLE_HOURS,
    DEFAULT_MAX_HOURS,
    OIDCClient,
    OIDCConfig,
    OIDCError,
    pkce_pair,
)
from .people import not_reserved
from .signin_page import signin_page

LINK = "invite"             # the issuer of a person who joined by link alone
MOST_DAYS = 30
MOST_WAITING = 1000         # sign-ins that may be under way at once
_STATE = "agenticledger_state"
_PRIVATE = {"Cache-Control": "no-store"}
_PICK = {"prompt": "select_account"}     # ask which account, also when only one is signed in there


class Google:
    id, name, issuer = "google", "Google", "https://accounts.google.com"

    def __init__(self, client_id, client_secret):
        self.oidc = OIDCClient(OIDCConfig(issuer=self.issuer, client_id=client_id, client_secret=client_secret,
                                          scopes="openid email profile"))

    def through(self, transport):
        self.oidc.transport = transport

    async def address(self, redirect, state, nonce, challenge, pick):
        return await self.oidc.authorize_url(redirect, state, nonce, challenge, **(_PICK if pick else {}))

    async def who(self, code, verifier, nonce, redirect):
        tokens = await self.oidc.exchange(code, verifier, redirect)
        claims = await self.oidc.verify_id_token(tokens["id_token"], nonce)
        if claims.get("email_verified") not in (True, "true") or not claims.get("email"):
            raise OIDCError("Google has not verified an email address for this account")
        return {"subject": str(claims["sub"]), "email": claims["email"], "name": claims.get("name")}


class GitHub:
    """Plain OAuth: GitHub signs nothing for us, so it is asked directly who the token belongs to."""
    id, name, issuer = "github", "GitHub", "https://github.com"

    def __init__(self, client_id, client_secret):
        self.client_id, self.client_secret, self.transport = client_id, client_secret, None

    def through(self, transport):
        self.transport = transport

    async def address(self, redirect, state, nonce, challenge, pick):
        return self.issuer + "/login/oauth/authorize?" + urlencode({
            "client_id": self.client_id, "redirect_uri": redirect, "scope": "user:email", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", **(_PICK if pick else {})})

    async def who(self, code, verifier, nonce, redirect):
        async with httpx.AsyncClient(timeout=10.0, transport=self.transport) as http:
            answer = await http.post(self.issuer + "/login/oauth/access_token", headers={"accept": "application/json"},
                                     data={"client_id": self.client_id, "client_secret": self.client_secret,
                                           "code": code, "redirect_uri": redirect, "code_verifier": verifier})
            given = answer.json() if answer.status_code == 200 else {}
            if not isinstance(given, dict) or not given.get("access_token"):     # a refusal also comes as 200
                raise OIDCError("GitHub refused the code exchange")
            headers = {"authorization": "Bearer " + given["access_token"], "accept": "application/vnd.github+json"}
            user = await http.get("https://api.github.com/user", headers=headers)
            mail = await http.get("https://api.github.com/user/emails", headers=headers)
        if user.status_code != 200 or mail.status_code != 200:
            raise OIDCError("GitHub did not say whose account this is")
        user, mail = user.json(), mail.json()
        # The number is the account. A login can be given up and taken by someone else.
        if type(user.get("id")) is not int:
            raise OIDCError("GitHub did not say whose account this is")
        email = next((m["email"] for m in mail if m.get("primary") is True and m.get("verified") is True), None)
        if not email:
            raise OIDCError("GitHub has not verified the primary email address of this account")
        return {"subject": str(user["id"]), "email": email, "name": user.get("name") or user.get("login")}


def accounts(settings):
    """{"google": (client ID, secret), ...} as ways to sign in. Half a setting stops the start."""
    ways = {}
    for kind in (Google, GitHub):
        client_id, secret = settings.get(kind.id) or (None, None)
        if bool(client_id) != bool(secret):
            raise ValueError(f"Sign-in with {kind.name} needs both AGENTICLEDGER_{kind.id.upper()}_CLIENT_ID and "
                             f"AGENTICLEDGER_{kind.id.upper()}_CLIENT_SECRET.")
        if client_id:
            ways[kind.id] = kind(client_id, secret)
    return ways


def invites_allowed(value):
    """AGENTICLEDGER_INVITES: on, off, or unset for the default."""
    word = value.strip().lower()
    if word not in ("", "on", "off", "true", "false", "1", "0"):
        raise ValueError("AGENTICLEDGER_INVITES is on or off")
    return None if not word else word in ("on", "true", "1")


def joined_by(person):
    """How a person came in, when the ledger itself decides what they may do. None for a company sign-in."""
    return {LINK: "link", Google.issuer: "google", GitHub.issuer: "github"}.get(person.get("issuer"))


def lasts(row, rules):
    """(idle, total) seconds a sign-in may last. Someone with only a link cannot sign in again by
    themself, so theirs lasts longer, unless the operator set a time."""
    idle, total = rules.idle_seconds, rules.max_seconds
    if row.get("issuer") == LINK:
        idle = 30 * 86400 if idle == DEFAULT_IDLE_HOURS * 3600 else idle
        total = 90 * 86400 if total == DEFAULT_MAX_HOURS * 3600 else total
    return idle, total


def _access(body):
    role, projects = body.get("role"), body.get("projects")
    if role not in (ROLE_VIEWER, ROLE_EDITOR, ROLE_ADMIN):
        raise HTTPException(400, "role is viewer, editor or admin.")
    if projects is not None:
        if (not isinstance(projects, list) or not 1 <= len(projects) <= 50
                or not all(isinstance(p, str) and 0 < len(p.strip()) <= 200 for p in projects)):
            raise HTTPException(400, "projects is a list of project names. Leave it out for all of them.")
        projects = sorted({p.strip() for p in projects})
        for project in projects:
            not_reserved(project)
    return role, projects


async def _body(request, allowed):
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.keys() - allowed:
        raise HTTPException(400, "Send only: " + ", ".join(sorted(allowed)) + ".")
    return body


def install(app, *, ways, invites, require_fleet, audit, same_origin, public_base, open_signin, forget, state_ok):
    """`ways`: the accounts people can sign in with. `invites`: whether an administrator may invite."""
    waiting = {}        # sign-ins under way: state -> what was asked

    async def admin(request):
        if not invites:
            raise HTTPException(404, "Invites are off here. AGENTICLEDGER_INVITES=on turns them on.")
        return await require_fleet(request, ROLE_ADMIN)

    def label(person):
        return person.get("email") or person.get("name") or person["id"]

    async def taken(who, but=None):
        """The person who already goes by this name. Two people under one name could not be told apart."""
        return next((p for p in await app.state.store.list_people()
                     if not p.get("removed_at") and p["id"] != but
                     and who.lower() in ((p.get("email") or "").lower(), (p.get("name") or "").lower())), None)

    def shown(row, now):
        state = ("ended" if row["revoked_at"] else "used" if row["accepted_at"]
                 else "expired" if row["expires_at"] <= now else "open")
        return {key: row[key] for key in ("id", "who", "role", "created_by", "created_at", "expires_at", "person_id")} | {
            "projects": json.loads(row["projects"]) if row["projects"] else None, "state": state}

    async def issue(request, actor, *, who, role, projects, days, person_id=None):
        secret, now = secrets.token_urlsafe(32), time.time()
        row = {"id": str(uuid.uuid4()), "token_hash": hash_token(secret), "who": who, "role": role,
               "projects": json.dumps(projects) if projects is not None else None, "person_id": person_id,
               "created_by": actor.name or actor.source, "created_at": now, "expires_at": now + days * 86400,
               "accepted_at": None, "revoked_at": None}
        await audit(actor, request, "signin_link" if person_id else "invite", row["id"],
                    f"for={who or 'anyone with the link'} role={role} days={days}"
                    + (f" scope={','.join(projects)}" if projects is not None else ""), required=True)
        await app.state.store.add_invite(row)
        # After the #, so it reaches no server log on its way here.
        return JSONResponse({**shown(row, now), "link": f"{public_base(request)}/app#join={secret}",
                             "note": "Send this link to that person only. It is shown once and works once."},
                            status_code=201, headers=_PRIVATE)

    async def invited(secret):
        row = await app.state.store.get_invite(hash_token(secret)) if isinstance(secret, str) and secret else None
        if row is None or shown(row, time.time())["state"] != "open":
            raise HTTPException(404, "This link does not work any more. It works once and runs out. Ask for a new one.")
        return row

    @app.get("/api/invites")
    async def list_invites(request: Request):
        await admin(request)
        now = time.time()
        return JSONResponse([shown(row, now) for row in await app.state.store.list_invites()], headers=_PRIVATE)

    @app.post("/api/invites")
    async def invite(request: Request):
        """A link that lets one person in, once."""
        actor = await admin(request)
        body = await _body(request, {"who", "role", "projects", "days"})
        role, projects = _access(body)
        who, days = body.get("who"), body.get("days", 7)
        if who is not None and (not isinstance(who, str) or not who.strip() or len(who) > 200 or not who.isprintable()):
            raise HTTPException(400, "who is the person's email address or name.")
        who = who.strip() if who else None
        if ways and who and "@" not in who:
            raise HTTPException(400, "who must be the email address of the account they will sign in with.")
        if not ways and not who:
            raise HTTPException(400, "Say who this is for. Their work is recorded under that name.")
        if type(days) is not int or not 1 <= days <= MOST_DAYS:
            raise HTTPException(400, f"days is a whole number from 1 to {MOST_DAYS}.")
        if who and await taken(who):
            raise HTTPException(409, f"{who} is already here. Change what they may do instead, or use another name.")
        return await issue(request, actor, who=who, role=role, projects=projects, days=days)

    @app.delete("/api/invites/{invite_id}")
    async def end_invite(invite_id: str, request: Request):
        actor = await admin(request)
        await audit(actor, request, "invite_end", invite_id)
        if not await app.state.store.end_invite(invite_id, time.time()):
            raise HTTPException(404, "There is no open invite with that ID.")
        return JSONResponse({"ended": True}, headers=_PRIVATE)

    async def ours(request, person_id):
        actor = await admin(request)
        person = await app.state.store.get_person(person_id)
        if person is None or person.get("removed_at"):
            raise HTTPException(404, "person not found")
        if joined_by(person) is None:
            raise HTTPException(409, "This person signs in through the company service. Their groups there decide.")
        return actor, person

    @app.post("/api/people/{person_id}/link")
    async def sign_in_link(person_id: str, request: Request):
        """For someone who joined by link and needs to sign in again, or on another device."""
        actor, person = await ours(request, person_id)
        if joined_by(person) != "link":
            raise HTTPException(409, "This person signs in with their own account and needs no link.")
        return await issue(request, actor, who=label(person), role=person["role"], projects=person.get("projects"),
                           days=1, person_id=person_id)

    @app.post("/api/people/{person_id}/access")
    async def change_access(person_id: str, request: Request):
        """What someone who was invited may do from now on."""
        actor, person = await ours(request, person_id)
        role, projects = _access(await _body(request, {"role", "projects"}))
        if actor.person_id == person_id:
            raise HTTPException(409, "You cannot change your own access. Ask another administrator.")
        await audit(actor, request, "person_access", person_id, f"{label(person)}: role={role}"
                    + (f" scope={','.join(projects)}" if projects is not None else ""), required=True)
        await app.state.store.set_access(person_id, role, projects)
        forget(person_id)
        return JSONResponse({"person_id": person_id, "role": role, "projects": projects}, headers=_PRIVATE)

    # Below, the caller is nobody yet. What they hold is the link.

    def from_here(request):
        if not same_origin(request):
            raise HTTPException(403, "Refused: this request did not come from the dashboard's own origin.")

    def offered(row):
        # A link for someone who joined by link signs them in, also after accounts were set up.
        return [] if row["person_id"] else [{"id": way.id, "name": way.name} for way in ways.values()]

    @app.post("/auth/join")
    async def look(request: Request):
        """What a link offers. Looking does not use it up, so a chat program's preview cannot spoil it."""
        from_here(request)
        row = await invited((await _body(request, {"link"})).get("link"))
        view = shown(row, time.time())
        return JSONResponse({"who": view["who"], "role": view["role"], "projects": view["projects"],
                             "again": bool(row["person_id"]), "accounts": offered(row)}, headers=_PRIVATE)

    async def use(row):
        # One statement decides, so of two people with the same link one gets in.
        if not await app.state.store.use_invite(row["id"], time.time()):
            raise HTTPException(404, "This link was just used. Ask for a new one.")

    @app.post("/auth/join/accept")
    async def accept(request: Request):
        """Sign in with the link alone."""
        from_here(request)
        row = await invited((await _body(request, {"link"})).get("link"))
        if offered(row):
            raise HTTPException(409, "Sign in with one of the accounts offered here.")
        store, now = app.state.store, time.time()
        projects = json.loads(row["projects"]) if row["projects"] else None
        if row["person_id"]:
            person = await store.get_person(row["person_id"])
            if person is None or person.get("removed_at"):
                raise HTTPException(403, "You were removed from this ledger. Ask an administrator.")
            await use(row)
        else:
            if await taken(row["who"]):
                raise HTTPException(409, f"Someone here already goes by {row['who']}. Ask for a new invite.")
            await use(row)
            person = await store.upsert_person(LINK, row["id"], email=None, name=row["who"], role=row["role"],
                                               groups=[], projects=projects, now=now)
        return await open_signin(request, person, JSONResponse({"signed_in": True}, headers=_PRIVATE), "an invite link")

    async def start(request, way_id, next_page, invite_id=None, pick=False):
        way = ways.get(way_id)
        if way is None:
            raise HTTPException(404, "That way to sign in is not set up here.")
        now = time.time()
        for old in [k for k, v in waiting.items() if now - v["at"] > 600]:
            del waiting[old]
        if len(waiting) >= MOST_WAITING:
            raise HTTPException(503, "Too many sign-ins are under way. Try again in a few minutes.")
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier, challenge = pkce_pair()
        try:
            url = await way.address(f"{public_base(request)}/auth/{way.id}/callback", state, nonce, challenge, pick)
        except (OIDCError, httpx.HTTPError):
            raise HTTPException(503, f"{way.name} could not be reached. Try again in a moment.") from None
        waiting[state] = {"way": way.id, "at": now, "nonce": nonce, "verifier": verifier, "next": next_page,
                          "invite": invite_id}
        return url, state

    def remember(request, response, state):
        # Only the browser that started a sign-in can finish it, so nobody can sign you in as themself.
        response.set_cookie(_STATE, state, max_age=600, path="/auth", httponly=True, samesite="lax",
                            secure=public_base(request).startswith("https"))
        return response

    @app.get("/auth/{way_id}/login")
    async def login(way_id: str, request: Request):
        after = request.query_params.get("next") or "/app"
        url, state = await start(request, way_id, after if state_ok(after) else "/app",
                                 pick=request.query_params.get("choose") == "1")
        return remember(request, RedirectResponse(url, status_code=302), state)

    @app.post("/auth/{way_id}/join")
    async def join_with(way_id: str, request: Request):
        from_here(request)
        row = await invited((await _body(request, {"link"})).get("link"))
        url, state = await start(request, way_id, "/app", row["id"], pick=True)
        waiting[state]["link"] = row["token_hash"]
        return remember(request, JSONResponse({"url": url}, headers=_PRIVATE), state)

    def again(way, next_page="/app", choose=False):
        return f"/auth/{way.id}/login?" + urlencode({**({"choose": 1} if choose else {}), "next": next_page})

    @app.get("/auth/{way_id}/callback")
    async def callback(way_id: str, request: Request):
        q = request.query_params
        held = waiting.pop(q.get("state") or "", None)
        way = ways.get(way_id)
        if (held is None or way is None or held["way"] != way.id or time.time() - held["at"] > 600
                or not secrets.compare_digest(request.cookies.get(_STATE, "").encode(), q["state"].encode())):
            await audit(None, request, "auth_refused", f"/auth/{way.id if way else 'unknown'}",
                        "sign-in unknown, expired or from another browser", actor_source="rejected")
            return signin_page("This sign-in has expired", "<p>It took more than ten minutes, or was started in another browser.</p>"
                               "<p>If you have an invite, open its link again.</p>", 400,
                               actions=[(f"Sign in with {way.name}", again(way)) if way else ("Back to sign-in", "/app")])
        retry = "<p>To try again, open your invite link again.</p>" if held["invite"] else ""
        try:
            if q.get("error") or not q.get("code"):
                raise OIDCError("the sign-in was not completed there")
            who = await way.who(q["code"], held["verifier"], held["nonce"], f"{public_base(request)}/auth/{way.id}/callback")
        except (OIDCError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
            why = str(error)[:200] if isinstance(error, OIDCError) else "an answer that could not be read"
            await audit(None, request, "auth_failed", f"/auth/{way.id}", why, actor_source="rejected")
            text = (f"<p>The sign-in was stopped at {way.name}.</p>" if q.get("error") else
                    f"<p>{way.name} did not confirm an account with a verified email address. Check there that your main address "
                    "is verified. An administrator can see the reason in the audit trail.</p>")
            return signin_page("Sign-in did not complete", text + retry, 400,
                               actions=[] if retry else [("Try again", again(way, held["next"], choose=True))])
        store, now = app.state.store, time.time()
        another = ("Use another account", again(way, held["next"], choose=True))

        async def refused(why, title, text, actions, status=403):
            await audit(None, request, "auth_refused", who["email"], why, actor_source="rejected")
            return signin_page(title, text, status, account=(f"Signed in with {way.name} as", who["email"]), actions=actions)

        person = await store.find_person(way.issuer, who["subject"])
        if person and person.get("removed_at"):
            return await refused("removed from this ledger", "Your access was removed",
                                 "<p>You were removed from this ledger. An administrator can let you back in.</p>", [another])
        row = await store.get_invite(held["link"]) if held["invite"] else None
        state = shown(row, now)["state"] if row else None
        if held["invite"] and state != "open":
            title = {"used": "This invite was already used", "expired": "This invite has run out"}.get(
                state, "This invite no longer works")
            return await refused("invite no longer open", title,
                                 "<p>You already joined with this account, so you can sign in without an invite.</p>" if person else
                                 "<p>An invite works once, for one person. Ask an administrator for a new one.</p>",
                                 [(f"Sign in with {way.name}", again(way))] if person else [], 404)
        if row and row["who"] and row["who"].lower() != who["email"].lower():
            return await refused(f"invite {row['id']} is for another address", "This invite is for another address",
                                 "<p>The invite was made for another email address, and it still works for that one.</p><p>Open the "
                                 "link again and choose that account, or ask an administrator for an invite for this address.</p>", [])
        other = await taken(who["email"], person and person["id"])
        if other:
            # They have shown that the address is theirs, so they may hear how it gets in.
            theirs = next((w for w in ways.values() if w.issuer == other.get("issuer")), None) \
                if (other.get("email") or "").lower() == who["email"].lower() else None
            if theirs and theirs is not way:
                return await refused("another person here has this address", f"Sign in with {theirs.name} instead",
                                     f"<p>This address already has access here through {theirs.name}. One address belongs to one "
                                     "person, so use the account you joined with.</p>",
                                     [(f"Sign in with {theirs.name}", again(theirs, held["next"])), another], 409)
            return await refused("another person here has this address", "This address is already in use here",
                                 "<p>Someone here already uses this address with another way to sign in. If that is you, sign in "
                                 "that way, or ask an administrator for a new sign-in link.</p>", [another], 409)
        if row is None and person is None:
            return await refused(f"no invite, via {way.name}", "You need an invite",
                                 "<p>Your sign-in worked, but this account has not been invited to this ledger yet.</p>"
                                 f"<ul><li><b>Have an invite link?</b> Open it, then choose {way.name}.</li>"
                                 "<li><b>No link yet?</b> Ask an administrator for an invite, and tell them the address above.</li></ul>",
                                 [another, ("Back to sign-in", "/app")])
        if row:
            await use(row)
        role, projects = ((row["role"], json.loads(row["projects"]) if row["projects"] else None) if row
                          else (person["role"], person.get("projects")))
        person = await store.upsert_person(way.issuer, who["subject"], email=who["email"], name=who["name"], role=role,
                                           groups=[], projects=projects, now=now)
        response = await open_signin(request, person, RedirectResponse(quote(held["next"], safe="/#?=&%"), status_code=302),
                                     way.name)
        response.delete_cookie(_STATE, path="/auth")
        return response
