"""People join by an invite: with their own Google or GitHub account, or with the link alone."""
import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from agenticledger import backup
from agenticledger.proxy.joining import accounts, invites_allowed
from agenticledger.proxy.oidc import OIDCConfig, b64url_encode

from .conftest import openai_response, visitor

HERE = {"sec-fetch-site": "same-origin"}
ADMIN = {"x-agenticledger-api-key": "master"}
KEYS = {"google": ("g-id", "g-secret"), "github": ("h-id", "h-secret")}
SIGNER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Accounts:
    """Google and GitHub as this ledger meets them, with one person signed in there."""

    def __init__(self):
        self.google = {"sub": "g-1", "email": "dana@example.org", "email_verified": True, "name": "Dana"}
        self.github = {"id": 71, "login": "dana", "name": None}
        self.mail = [{"email": "old@example.org", "primary": False, "verified": True},
                     {"email": "dana@example.org", "primary": True, "verified": True}]
        self.nonce, self.asked = None, []

    def __call__(self, request):
        host, path = request.url.host, request.url.path
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()} if request.method == "POST" else {}
        self.asked.append((host + path, form))
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": "https://accounts.google.com", "jwks_uri": "https://www.googleapis.com/keys",
                "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth", "token_endpoint": "https://oauth2.googleapis.com/token"})
        if path == "/keys":
            n = SIGNER.public_key().public_numbers()
            as_text = lambda v: b64url_encode(v.to_bytes((v.bit_length() + 7) // 8, "big"))  # noqa: E731
            return httpx.Response(200, json={"keys": [{"kty": "RSA", "kid": "k", "n": as_text(n.n), "e": as_text(n.e)}]})
        if path == "/token":
            parts = [{"alg": "RS256", "kid": "k"}, {"iss": "https://accounts.google.com", "aud": "g-id", "exp": time.time() + 60,
                                                   "nonce": self.nonce, **self.google}]
            text = ".".join(b64url_encode(json.dumps(p).encode()) for p in parts)
            return httpx.Response(200, json={"access_token": "a", "id_token": text + "." + b64url_encode(
                SIGNER.sign(text.encode(), padding.PKCS1v15(), hashes.SHA256()))})
        if path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "gh-token"} if form.get("code") == "good" else {"error": "bad_verification_code"})
        assert request.headers["authorization"] == "Bearer gh-token"
        return httpx.Response(200, json=self.github if path == "/user" else self.mail)


@pytest.fixture
def ledger(proxy, monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master")

    def start(**more):
        client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), personal_keys=True, **more)
        outside = Accounts()
        for way in client.app.state.ways.values():
            way.through(httpx.MockTransport(outside))
        return client, outside
    return start


def browser(client):
    return visitor(client, headers=HERE)


def invite(client, admin=ADMIN, **body):
    made = client.post("/api/invites", headers=admin, json={"role": "viewer", **body})
    assert made.status_code == 201, made.text
    return made.json()


def link(made):
    base, _, secret = made["link"].partition("#join=")
    assert base.endswith("/app") and len(secret) > 40
    return {"link": secret}


def with_account(who, way, outside, body=None, code="good"):
    if body:
        begun = who.post(f"/auth/{way}/join", json=body)
        assert begun.status_code == 200, begun.text
        url = begun.json()["url"]
    else:
        begun = who.get(f"/auth/{way}/login", follow_redirects=False)
        url = begun.headers["location"]
    asked = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert asked["code_challenge_method"] == "S256" and asked["redirect_uri"].endswith(f"/auth/{way}/callback")
    outside.nonce = asked.get("nonce")
    return who.get(f"/auth/{way}/callback", params={"code": code, "state": asked["state"]}, follow_redirects=False)


def me(who):
    return who.get("/api/whoami").json()


# ── by link alone ────────────────────────────────────────────────────────────

def test_a_link_lets_one_person_in_once(ledger):
    c, _ = ledger()
    assert c.get("/auth/status").json() == {"enabled": False, "people": True, "invites": True, "accounts": [],
                                            "provider": None, "login": None}
    made = invite(c, who="Dana", projects=["alpha"])
    dana, late = browser(c), browser(c)
    for _ in range(2):      # looking does not use it up
        assert dana.post("/auth/join", json=link(made)).json() == {
            "who": "Dana", "role": "viewer", "projects": ["alpha"], "again": False, "accounts": []}
    assert dana.post("/auth/join/accept", json=link(made)).status_code == 200
    assert (me(dana)["name"], me(dana)["role"], me(dana)["projects"]) == ("Dana", "viewer", ["alpha"])
    assert late.post("/auth/join/accept", json=link(made)).status_code == 404
    assert late.post("/auth/join", json=link(made)).status_code == 404
    listed = c.get("/api/invites", headers=ADMIN)
    assert [i["state"] for i in listed.json()] == ["used"] and link(made)["link"] not in listed.text
    assert dana.get("/api/invites").status_code == 403
    # The name on the work is the one the administrator gave, and no one else can take it.
    token = dana.post("/api/me/keys", json={"name": "Laptop"}).json()["token"]
    done = c.post("/v1/chat/completions", headers={"x-agenticledger-ingest-key": token, "x-agenticledger-user-id": "Sam"},
                  json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    row = c.get("/api/calls/" + done.headers["x-agenticledger-action-id"], headers=ADMIN).json()
    assert row.get("call", row)["user_id"] == "Dana"
    assert c.post("/api/invites", headers=ADMIN, json={"role": "viewer", "who": "DANA"}).status_code == 409


def test_a_link_can_run_out_or_be_ended(ledger):
    c, _ = ledger()
    one, two = invite(c, who="A"), invite(c, who="B")
    assert c.delete("/api/invites/" + one["id"], headers=ADMIN).status_code == 200
    assert browser(c).post("/auth/join/accept", json=link(one)).status_code == 404
    c.portal.call(c.app.state.store._change, "UPDATE invites SET expires_at=1 WHERE id=?", [two["id"]])
    assert browser(c).post("/auth/join/accept", json=link(two)).status_code == 404
    assert c.delete("/api/invites/" + one["id"], headers=ADMIN).status_code == 404
    assert c.get("/api/people", headers=ADMIN).json() == []


def test_two_people_with_one_link(ledger):
    c, _ = ledger()
    made = invite(c, who="Dana")
    row = c.app.state.store
    row = c.portal.call(row.list_invites)[0]
    assert [c.portal.call(c.app.state.store.use_invite, row["id"], time.time()) for _ in range(2)] == [1, 0]
    assert browser(c).post("/auth/join/accept", json=link(made)).status_code == 404


def test_another_device_and_leaving(ledger):
    c, _ = ledger()
    dana = browser(c)
    dana.post("/auth/join/accept", json=link(invite(c, who="Dana", role="editor")))
    who = c.get("/api/people", headers=ADMIN).json()[0]
    assert who["joined_by"] == "link"
    again = c.post(f"/api/people/{who['id']}/link", headers=ADMIN).json()
    phone = browser(c)
    assert phone.post("/auth/join", json=link(again)).json()["again"] is True
    assert phone.post("/auth/join/accept", json=link(again)).status_code == 200
    assert me(phone)["person_id"] == me(dana)["person_id"] and len(c.get("/api/people", headers=ADMIN).json()) == 1
    spare = c.post(f"/api/people/{who['id']}/link", headers=ADMIN).json()
    c.post(f"/api/people/{who['id']}/remove", headers=ADMIN)
    assert phone.get("/api/whoami").status_code == 401
    assert browser(c).post("/auth/join/accept", json=link(spare)).status_code == 403
    assert c.post(f"/api/people/{who['id']}/link", headers=ADMIN).status_code == 404


def test_a_link_sign_in_outlasts_the_night(ledger):
    for rules, days, alive in ((None, 3, True), (None, 31, False), (OIDCConfig(idle_seconds=3600), 1, False)):
        c, _ = ledger(oidc_config=rules)
        dana = browser(c)
        dana.post("/auth/join/accept", json=link(invite(c, who="Dana")))
        c.portal.call(c.app.state.store._change, "UPDATE signins SET last_seen_at=last_seen_at-? WHERE 1=1", [days * 86400.0])
        assert (dana.get("/api/whoami").status_code == 200) is alive


def test_access_changes_at_once(ledger):
    c, _ = ledger()
    boss = browser(c)
    boss.post("/auth/join/accept", json=link(invite(c, who="Boss", role="admin")))
    dana = browser(c)
    dana.post("/auth/join/accept", json=link(invite(c, who="Dana", role="editor")))
    ids = {p["name"]: p["id"] for p in c.get("/api/people", headers=ADMIN).json()}
    assert boss.post(f"/api/people/{ids['Dana']}/access", json={"role": "viewer", "projects": ["beta"]}).status_code == 200
    assert (me(dana)["role"], me(dana)["projects"]) == ("viewer", ["beta"])
    assert boss.post(f"/api/people/{ids['Boss']}/access", json={"role": "viewer"}).status_code == 409
    assert dana.post(f"/api/people/{ids['Boss']}/access", json={"role": "viewer"}).status_code == 403
    for bad in ({"role": "root"}, {"role": "viewer", "projects": []}, {"role": "viewer", "projects": ["person:x"]}, {"role": "ingest"}):
        assert boss.post(f"/api/people/{ids['Dana']}/access", json=bad).status_code == 400


def test_another_site_cannot_use_a_link(ledger):
    c, _ = ledger()
    made = invite(c, who="Dana")
    hostile = visitor(c, headers={"origin": "https://evil.example", "sec-fetch-site": "cross-site"})
    for path in ("/auth/join", "/auth/join/accept", "/auth/github/join"):
        assert hostile.post(path, json=link(made)).status_code == 403


# ── with an account ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("way", ["google", "github"])
def test_an_account_and_an_invite(ledger, way):
    c, outside = ledger(account_config=KEYS)
    dana = browser(c)
    refused = with_account(dana, way, outside)
    assert refused.status_code == 403 and "You need an invite" in refused.text and "dana@example.org" in refused.text
    assert f'href="/auth/{way}/login?choose=1&amp;next=%2Fapp"' in refused.text      # and can try another account
    made = invite(c, who="Dana@example.org", role="editor", projects=["alpha"])
    assert [a["id"] for a in dana.post("/auth/join", json=link(made)).json()["accounts"]] == ["google", "github"]
    assert dana.post("/auth/join/accept", json=link(made)).status_code == 409   # the link alone is not enough here
    done = with_account(dana, way, outside, link(made))
    assert done.status_code == 302 and done.headers["location"] == "/app"
    assert (me(dana)["name"], me(dana)["role"], me(dana)["projects"]) == ("dana@example.org", "editor", ["alpha"])
    # Next time no link is needed, and what an administrator changed since holds.
    person = me(dana)["person_id"]
    c.post(f"/api/people/{person}/access", headers=ADMIN, json={"role": "viewer"})
    laptop = browser(c)
    assert with_account(laptop, way, outside).status_code == 302
    assert (me(laptop)["person_id"], me(laptop)["role"], me(laptop)["projects"]) == (person, "viewer", None)
    c.post(f"/api/people/{person}/remove", headers=ADMIN)
    assert "removed" in with_account(laptop, way, outside).text
    assert "removed" in with_account(laptop, way, outside, link(invite(c))).text   # nor does a new invite undo it
    assert laptop.get("/api/whoami").status_code == 401
    secrets = [form.get("client_secret") for _, form in outside.asked if form]
    assert set(secrets) == {KEYS[way][1]} and all(form.get("code_verifier") for _, form in outside.asked if form)


def test_an_invite_for_someone_else(ledger):
    c, outside = ledger(account_config=KEYS)
    made = invite(c, who="erin@example.org")
    refused = with_account(browser(c), "google", outside, link(made))
    assert refused.status_code == 403 and "another email address" in refused.text
    assert c.get("/api/invites", headers=ADMIN).json()[0]["state"] == "open"    # Erin can still use it
    assert c.post("/api/invites", headers=ADMIN, json={"role": "viewer", "who": "Erin"}).status_code == 400


def test_an_address_nobody_verified(ledger):
    c, outside = ledger(account_config=KEYS)
    outside.google["email_verified"] = False
    outside.mail[1]["verified"] = False
    for way in ("google", "github"):
        assert with_account(browser(c), way, outside, link(invite(c))).status_code == 400
    assert c.get("/api/people", headers=ADMIN).json() == []


def test_answers_that_make_no_sense(ledger):
    c, outside = ledger(account_config=KEYS)
    assert with_account(browser(c), "github", outside, link(invite(c)), code="bad").status_code == 400
    for user, mail in (({"id": "71"}, outside.mail), ({}, outside.mail), ([], outside.mail), (outside.github, {"message": "no"})):
        outside.github, outside.mail, kept = user, mail, (outside.github, outside.mail)
        assert with_account(browser(c), "github", outside, link(invite(c))).status_code == 400
        outside.github, outside.mail = kept


def test_one_name_is_one_person(ledger):
    c, outside = ledger(account_config=KEYS)
    assert with_account(browser(c), "google", outside, link(invite(c))).status_code == 302
    clash = with_account(browser(c), "github", outside, link(invite(c)))
    assert clash.status_code == 409 and "Sign in with Google instead" in clash.text


def test_the_same_address_is_sent_to_the_account_that_has_access(ledger):
    c, outside = ledger(account_config=KEYS)
    assert with_account(browser(c), "github", outside, link(invite(c))).status_code == 302
    made = invite(c)
    for body in (None, link(made)):
        sent = with_account(browser(c), "google", outside, body)
        assert sent.status_code == 409 and "Sign in with GitHub instead" in sent.text and "/auth/github/login" in sent.text
    assert "need an invite" not in sent.text
    # Someone who only took the address as a name does not get named as an account.
    outside.google["email"] = "erin@example.org"
    person = c.get("/api/people", headers=ADMIN).json()[0]["id"]
    c.portal.call(c.app.state.store._change, "UPDATE people SET name=? WHERE id=?", ["erin@example.org", person])
    clash = with_account(browser(c), "google", outside)
    assert clash.status_code == 409 and "already in use here" in clash.text and "GitHub" not in clash.text


def test_an_invite_that_is_over_says_what_to_do(ledger):
    c, outside = ledger(account_config=KEYS)
    made, dana = invite(c), browser(c)
    urls = [dana.post("/auth/google/join", json=link(made)).json()["url"] for _ in range(2)]

    def finish(url):
        asked = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert asked["prompt"] == "select_account"      # an invite is for good, so the account is always asked for
        outside.nonce = asked["nonce"]
        dana.cookies.set("agenticledger_state", asked["state"])
        return dana.get("/auth/google/callback", params={"code": "good", "state": asked["state"]}, follow_redirects=False)
    assert finish(urls[0]).status_code == 302
    dana.cookies.clear()
    again = finish(urls[1])
    assert again.status_code == 404 and "already used" in again.text and "sign in without an invite" in again.text


def test_what_a_refusal_page_can_do(ledger):
    c, outside = ledger(account_config=KEYS)
    outside.google["email"] = '"><img src=x onerror=alert(1)>@example.org'
    page = with_account(browser(c), "google", outside)
    assert page.status_code == 403 and "<img src=x" not in page.text and "&lt;img src=x" in page.text
    rules = page.headers["content-security-policy"]
    script = re.search(r"<script>(.*?)</script>", page.text, re.S)[1]
    assert "default-src 'none'" in rules and "unsafe-inline" not in rules.split("script-src")[1]
    assert base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() in rules
    assert page.headers["x-frame-options"] == "DENY" and page.headers["cache-control"] == "no-store"
    who = browser(c)
    for path, asked in (("/auth/google/login", False), ("/auth/google/login?choose=1", True), ("/auth/github/login?choose=1", True)):
        assert ("prompt=select_account" in who.get(path, follow_redirects=False).headers["location"]) is asked
    stopped = who.get("/auth/github/login", follow_redirects=False).headers["location"]
    state = parse_qs(urlsplit(stopped).query)["state"][0]
    page = who.get("/auth/github/callback", params={"error": "access_denied", "state": state})
    assert page.status_code == 400 and "stopped at GitHub" in page.text and "Try again" in page.text


def test_only_the_browser_that_started_can_finish(ledger):
    c, outside = ledger(account_config=KEYS)
    attacker, victim = browser(c), browser(c)
    url = attacker.post("/auth/github/join", json=link(invite(c))).json()["url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    answer = victim.get("/auth/github/callback", params={"code": "good", "state": state}, follow_redirects=False)
    assert answer.status_code == 400 and victim.get("/api/whoami").status_code == 401
    assert victim.get("/auth/github/callback", params={"code": "good", "state": "x"}).status_code == 400
    assert victim.get("/auth/other/login").status_code == 404


@pytest.mark.parametrize("path", ["https://evil.example", "//evil.example", "/\\evil.example", "/app\r\nx: y"])
def test_sign_in_never_leads_to_another_site(ledger, path):
    c, outside = ledger(account_config=KEYS)
    dana = browser(c)
    with_account(dana, "github", outside, link(invite(c)))
    begun = dana.get("/auth/github/login", params={"next": path}, follow_redirects=False)
    state = parse_qs(urlsplit(begun.headers["location"]).query)["state"][0]
    done = dana.get("/auth/github/callback", params={"code": "good", "state": state}, follow_redirects=False)
    assert done.headers["location"] == "/app"


# ── settings ─────────────────────────────────────────────────────────────────

def test_a_company_sign_in_keeps_deciding(ledger, monkeypatch):
    company = OIDCConfig(issuer="http://idp.test", client_id="x")
    c, _ = ledger(oidc_config=company)
    assert c.post("/api/invites", headers=ADMIN, json={"role": "viewer", "who": "A"}).status_code == 404
    c, _ = ledger(oidc_config=company, invites=True)
    assert invite(c, who="A")["state"] == "open"


def test_settings_that_cannot_work(proxy, monkeypatch):
    monkeypatch.delenv("AGENTICLEDGER_API_KEY", raising=False)
    with pytest.raises(ValueError, match="AGENTICLEDGER_API_KEY"):
        proxy(account_config=KEYS)
    with pytest.raises(ValueError, match="needs both"):
        accounts({"github": ("id", None)})
    assert [invites_allowed(v) for v in ("", "on", "OFF")] == [None, True, False]
    with pytest.raises(ValueError):
        invites_allowed("maybe")
    c = proxy()     # an open ledger on this machine has nobody to tell apart
    assert c.get("/auth/status").json()["people"] is False
    assert c.post("/api/invites", json={"role": "viewer", "who": "A"}).status_code == 404


def test_a_restore_does_not_bring_a_used_link_back(ledger, tmp_path):
    path = tmp_path / "l.db"
    c, _ = ledger(dsn=f"sqlite:///{path}")
    made, dana = invite(c, who="Dana", role="admin"), browser(c)
    kept = tmp_path / "one.backup"
    sam = browser(c)
    sam.post("/auth/join/accept", json=link(invite(c, who="Sam", role="admin")))
    backup.back_up(path, kept)
    dana.post("/auth/join/accept", json=link(made))
    c.post(f"/api/people/{me(sam)['person_id']}/access", headers=ADMIN, json={"role": "viewer"})
    backup.restore(kept, path, replace=True)
    c, _ = ledger(dsn=f"sqlite:///{path}")
    assert browser(c).post("/auth/join/accept", json=link(made)).status_code == 404
    assert [(p["name"], p["role"]) for p in c.get("/api/people", headers=ADMIN).json()] == [("Sam", "viewer")]
