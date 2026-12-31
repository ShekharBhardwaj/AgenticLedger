"""People and the keys they own.

A key that belongs to a person puts that person's name on every call made
with it. What the caller writes as the user is kept beside the name, as a
label. A key that belongs to nobody works as it always did, and its calls
carry no person.
"""
import json
import time
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .agent_signin import signed_in
from .auth import ROLE_ADMIN, ROLE_INGEST, ROLE_VIEWER, generate_token

OWN = "person:"      # among the projects a person may see, their own work stands under this name
MOST_KEYS = 20
MOST_DAYS = 90
_PRIVATE = {"Cache-Control": "no-store"}
_PERSONAL = json.dumps({"personal": True})


def name_of(row):
    """How a person is written on a record: the same everywhere, so it can be searched and erased."""
    return row.get("person_email") or row.get("person_name") or row.get("person_id")


def personal(card):
    """A key its owner made. It names no team."""
    return card.get("entitlements") == _PERSONAL


def sees(row, own_only):
    """What a signed-in person may see: None is everything their role allows. With own_only, everyone but
    an administrator sees their own work, and the projects their groups grant."""
    granted = row.get("projects")
    if own_only and row["role"] != ROLE_ADMIN:
        return frozenset([*(granted or ()), OWN + row["person_id"]])
    return None if granted is None else frozenset(granted)


def members_see(value):
    """AGENTICLEDGER_MEMBERS_SEE. A misspelling must not quietly show everyone everything."""
    if value.strip().lower() not in ("", "all", "own"):
        raise ValueError("AGENTICLEDGER_MEMBERS_SEE is all or own")
    return value.strip().lower() == "own"


def not_reserved(name):
    if name.startswith(OWN):
        raise HTTPException(400, f'A project name cannot start with "{OWN}".')


def owned(card, meta):
    """The call's labels, with the key's owner as the user."""
    if not card or not card.get("person_id"):
        return meta
    name, said = name_of(card), meta.get("user_id")
    return {**meta, "person_id": card["person_id"], "user_id": name, "user_label": said if said != name else None}


async def owner(store, person_id):
    """Check the person an administrator gives a key to."""
    if person_id is None:
        return None
    person = await store.get_person(person_id) if isinstance(person_id, str) else None
    if person is None or person.get("removed_at"):
        raise HTTPException(400, "person_id must be a person who can sign in here. GET /api/people lists them.")
    return person_id


def install(app, require, require_fleet, audit, forget, enabled):
    async def me(request, making=False):
        actor = await require(request, ROLE_VIEWER)
        if making and not enabled:
            raise HTTPException(404, "Personal keys are off. An administrator can turn them on with "
                                     "AGENTICLEDGER_PERSONAL_KEYS=on.")
        if actor.source != "sso" or not actor.person_id:
            raise HTTPException(403, "Sign in as yourself to manage your own keys.")
        return actor

    async def keys_of(person_id):
        return [row for row in await app.state.store.list_tokens() if row.get("person_id") == person_id]

    def shown(row):
        return {key: row.get(key) for key in ("token_id", "name", "role", "created_at", "expires_at", "revoked_at")} | {
            "personal": personal(row), "program": signed_in(row)}

    @app.get("/api/me/keys")
    async def my_keys(request: Request):
        """Every key that carries my name: the ones I made and the ones an administrator gave me."""
        actor = await me(request)
        return JSONResponse([shown(row) for row in await keys_of(actor.person_id)], headers=_PRIVATE)

    @app.post("/api/me/keys")
    async def make_key(request: Request):
        """A key for my own agents. It opens the relay, reads nothing, and puts my name on each call."""
        actor = await me(request, making=True)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or body.keys() - {"name", "days"}:
            raise HTTPException(400, "Send a name, and days if 30 is not right.")
        name, days = body.get("name"), body.get("days", 30)
        if not isinstance(name, str) or not name.strip() or len(name) > 80 or not name.isprintable():
            raise HTTPException(400, "Give the key a short name, such as the computer it is for.")
        if type(days) is not int or not 1 <= days <= MOST_DAYS:
            raise HTTPException(400, f"days is a whole number from 1 to {MOST_DAYS}.")
        now = time.time()
        live = [row for row in await keys_of(actor.person_id)
                if not signed_in(row) and not row.get("revoked_at") and (row.get("expires_at") or now + 1) > now]
        if len(live) >= MOST_KEYS:
            raise HTTPException(409, f"You already have {MOST_KEYS} keys. End one first.")
        raw, digest = generate_token()
        token_id = str(uuid.uuid4())
        await audit(actor, request, "personal_key_issue", token_id, f"name={name.strip()} days={days}", required=True)
        await app.state.store.create_token(token_id, name.strip(), digest, ROLE_INGEST, now, now + days * 86400,
                                           entitlements=_PERSONAL, person_id=actor.person_id)
        return JSONResponse({"token": raw, "token_id": token_id, "name": name.strip(), "expires_at": now + days * 86400,
                             "note": "Store this key now. It is shown only once."}, status_code=201, headers=_PRIVATE)

    @app.delete("/api/me/keys/{token_id}")
    async def end_key(token_id: str, request: Request):
        actor = await me(request)
        if not any(row["token_id"] == token_id for row in await keys_of(actor.person_id)):
            raise HTTPException(404, "You have no key with that ID.")
        await audit(actor, request, "personal_key_revoke", token_id)
        if not await app.state.store.revoke_token(token_id, time.time()):
            raise HTTPException(404, "That key has already ended.")
        return JSONResponse({"revoked": True}, headers=_PRIVATE)

    async def target(request, person_id):
        actor = await require_fleet(request, ROLE_ADMIN)
        person = await app.state.store.get_person(person_id)
        if person is None:
            raise HTTPException(404, "person not found")
        return actor, person, person.get("email") or person.get("name") or person_id

    @app.post("/api/people/{person_id}/remove")
    async def remove(person_id: str, request: Request):
        """The person leaves: sign-ins and every key they own end at once, and they cannot come back in."""
        actor, person, name = await target(request, person_id)
        if actor.person_id == person_id:
            raise HTTPException(409, "You cannot remove yourself. Ask another administrator.")
        await audit(actor, request, "person_remove", person_id, f"{name} removed", required=True)
        ended = await app.state.store.remove_person(person_id, time.time())
        forget(person_id)
        return JSONResponse({"person_id": person_id, "signins_ended": ended["signins_ended"],
                             "keys_ended": ended["keys_ended"]}, headers=_PRIVATE)

    @app.post("/api/people/{person_id}/restore")
    async def restore(person_id: str, request: Request):
        """Let a removed person sign in again. Their old keys stay ended."""
        actor, person, name = await target(request, person_id)
        await audit(actor, request, "person_restore", person_id, f"{name} may sign in again", required=True)
        await app.state.store.restore_person(person_id)
        return JSONResponse({"person_id": person_id, "removed": False}, headers=_PRIVATE)
