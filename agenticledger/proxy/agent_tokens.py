"""Tokens from an identity service, for callers of the agent gateway.

The ledger is told which services it trusts. A caller arrives with a
signed token (a JWT) from one of them. The ledger checks the signature,
the issuer, the expiry, and that the token was made for this gateway.
It does not ask the service whether a token was revoked, so tokens are
expected to be short-lived.

Keys come from a local file or from the service's key address. With a
file the ledger checks tokens with no outside call at all.
"""
import asyncio
import base64
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx2 as httpx

ALGORITHMS = ("RS256", "ES256", "EdDSA")
MAX_TOKEN = 16 * 1024
SKEW = 30                 # seconds of clock difference that are forgiven
FRESH = 600               # fetched keys are used this long before a new fetch is tried
STALE = 3600              # and never longer than this when the service cannot be reached
RETRY = 60                # an unknown key ID triggers at most one fetch in this time
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}")
_SETTINGS = {"issuer", "audience", "keys_url", "keys_file", "roles_claim"}


class TokenError(Exception):
    """The token is refused. The message is for the operator's log, never for the caller."""


def _decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _number(text):
    return int.from_bytes(_decode(text), "big")


def _public_key(jwk):
    """The key and the one signing method it may be used with."""
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

    kind = jwk.get("kty")
    if kind == "RSA":
        key = rsa.RSAPublicNumbers(_number(jwk["e"]), _number(jwk["n"])).public_key()
        if key.key_size < 2048:
            raise ValueError("RSA keys must be at least 2048 bits.")
        return key, "RS256"
    if kind == "EC" and jwk.get("crv") == "P-256":
        return ec.EllipticCurvePublicNumbers(_number(jwk["x"]), _number(jwk["y"]), ec.SECP256R1()).public_key(), "ES256"
    if kind == "OKP" and jwk.get("crv") == "Ed25519":
        return ed25519.Ed25519PublicKey.from_public_bytes(_decode(jwk["x"])), "EdDSA"
    raise ValueError("Unsupported key type.")


def parse_keys(document):
    """Usable signing keys from a JWKS document, by key ID. Other keys are skipped."""
    if isinstance(document, (str, bytes)):
        document = json.loads(document)
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise ValueError("Expected a JWKS document with a keys list.")
    found = {}
    for jwk in document["keys"][:64]:
        if not isinstance(jwk, dict) or jwk.get("use", "sig") != "sig":
            continue
        try:
            key, method = _public_key(jwk)
        except (KeyError, ValueError, TypeError):
            continue
        if jwk.get("alg", method) != method:
            continue
        found[str(jwk.get("kid", ""))] = (key, method)
    return found


def _verify(key, method, signed, signature):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    try:
        if method == "RS256":
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        elif method == "ES256":
            if len(signature) != 64:
                raise InvalidSignature
            pair = encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big"))
            key.verify(pair, signed, ec.ECDSA(hashes.SHA256()))
        else:
            key.verify(signature, signed)
    except InvalidSignature:
        raise TokenError("the signature does not verify") from None


def _claim(claims, path):
    for step in path.split("."):
        if not isinstance(claims, dict):
            return None
        claims = claims.get(step)
    return claims


class Issuer:
    """One trusted identity service."""

    def __init__(self, name, raw):
        if not isinstance(raw, dict) or raw.keys() - _SETTINGS:
            raise ValueError(f"Issuer {name}: use issuer, audience, one of keys_url or keys_file, and roles_claim.")
        self.name, self.issuer, self.audience = name, raw.get("issuer"), raw.get("audience")
        self.roles_claim = raw.get("roles_claim", "roles")
        for label, value in (("issuer", self.issuer), ("audience", self.audience), ("roles_claim", self.roles_claim)):
            if not isinstance(value, str) or not value or len(value) > 512 or not value.isprintable():
                raise ValueError(f"Issuer {name}: {label} must be a short piece of text.")
        self.url, self.file = raw.get("keys_url"), raw.get("keys_file")
        if (self.url is None) == (self.file is None):
            raise ValueError(f"Issuer {name}: give exactly one of keys_url and keys_file.")
        self._keys, self._loaded, self._tried, self._stamp = {}, 0.0, 0.0, None
        self._lock = asyncio.Lock()
        if self.file is not None:
            if not isinstance(self.file, str) or not Path(self.file).expanduser().is_absolute():
                raise ValueError(f"Issuer {name}: keys_file must be a full path.")
            self.file = Path(self.file).expanduser()
            self._read_file()
            if not self._keys:
                raise ValueError(f"Issuer {name}: {self.file} holds no RS256, ES256 or EdDSA signing key.")
        else:
            parts = urlsplit(self.url) if isinstance(self.url, str) else None
            local = parts is not None and parts.hostname in ("localhost", "127.0.0.1", "::1")
            if (parts is None or not parts.hostname or parts.username or parts.password or parts.fragment
                    or parts.scheme not in ("https", "http") or (parts.scheme == "http" and not local)):
                raise ValueError(f"Issuer {name}: keys_url must be an https address (plain http only on this machine) with no sign-in details.")

    def summary(self):
        return {"id": self.name, "issuer": self.issuer, "audience": self.audience,
                "keys": "file" if self.file is not None else "address", "roles_claim": self.roles_claim}

    def _read_file(self):
        try:
            stamp = os.stat(self.file).st_mtime_ns
            if stamp != self._stamp:
                self._keys, self._stamp = parse_keys(self.file.read_bytes()), stamp
        except (OSError, ValueError) as error:
            if self._stamp is None:
                raise ValueError(f"Issuer {self.name}: cannot read keys from {self.file}: {error}") from None
            # A broken replacement file never widens trust: the keys already loaded stay.

    async def _fetch(self, transport, now):
        self._tried = now
        try:
            async with httpx.AsyncClient(transport=transport, timeout=5, follow_redirects=False) as client:
                reply = await client.get(self.url, headers={"accept": "application/json"})
            if reply.status_code != 200 or len(reply.content) > 256 * 1024:
                raise ValueError
            self._keys, self._loaded = parse_keys(reply.content), now
        except (httpx.HTTPError, ValueError):
            if now - self._loaded > STALE:
                self._keys = {}

    async def _key(self, kid, transport, now):
        if self.file is not None:
            self._read_file()
            return self._pick(kid)
        async with self._lock:
            if now - self._loaded > FRESH and now - self._tried > RETRY:
                await self._fetch(transport, now)
            if kid not in self._keys and now - self._tried > RETRY:
                await self._fetch(transport, now)
            if now - self._loaded > STALE:
                return None
            return self._pick(kid)

    def _pick(self, kid):
        # A token that names no key is checked against the issuer's only key, if it has just one.
        if not kid and len(self._keys) == 1:
            return next(iter(self._keys.values()))
        return self._keys.get(kid)

    async def verify(self, token, header, claims, transport=None, now=None):
        """Raise TokenError unless every check passes."""
        now = time.time() if now is None else now
        method = header.get("alg")
        if method not in ALGORITHMS:
            raise TokenError(f"signing method {method!r} is not accepted; use RS256, ES256 or EdDSA")
        if "crit" in header:
            raise TokenError("the token demands an extension the ledger does not know")
        kid = header.get("kid", "")
        found = await self._key(kid if isinstance(kid, str) else "", transport, now)
        if found is None:
            raise TokenError("the signing key is not among this issuer's keys")
        key, expected = found
        if method != expected:
            raise TokenError("the signing method does not match the key")
        head, body, signature = token.split(".")
        _verify(key, method, f"{head}.{body}".encode("ascii"), _decode(signature))
        if claims.get("iss") != self.issuer:
            raise TokenError("the issuer does not match")
        audience = claims.get("aud")
        if self.audience not in (audience if isinstance(audience, list) else [audience]):
            raise TokenError("the token was made for a different audience")
        expires, starts = claims.get("exp"), claims.get("nbf", 0)
        if type(expires) not in (int, float) or expires <= now - SKEW:
            raise TokenError("the token has expired or carries no expiry")
        if type(starts) not in (int, float) or starts > now + SKEW:
            raise TokenError("the token is not valid yet")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject or len(subject) > 256 or not subject.isprintable():
            raise TokenError("the token carries no usable subject")
        roles = _claim(claims, self.roles_claim)
        if roles is not None and (not isinstance(roles, list) or not all(isinstance(r, str) for r in roles)):
            raise TokenError("the roles claim is not a list of names")
        return subject, roles or []


def issuers(raw):
    if not isinstance(raw, dict) or len(raw) > 16 or not all(isinstance(k, str) and _NAME.fullmatch(k) for k in raw):
        raise ValueError("Name up to 16 issuers in lowercase.")
    found = {name: Issuer(name, entry) for name, entry in raw.items()}
    if len({i.issuer for i in found.values()}) != len(found):
        raise ValueError("Two issuers share one issuer address. List each identity service once.")
    return found


def unverified(token):
    """Header and claims of something shaped like a JWT, before any trust. None if it is not one."""
    if len(token) > MAX_TOKEN or token.count(".") != 2:
        return None
    try:
        head, body, _ = token.split(".")
        header, claims = json.loads(_decode(head)), json.loads(_decode(body))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        return None
    return header, claims
