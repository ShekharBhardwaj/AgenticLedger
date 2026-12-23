"""
Scoped, hashed, revocable API tokens with roles.

Auth is enforced only when AGENTICLEDGER_API_KEY is set. When it is:

* the master key (``x-agenticledger-api-key`` header) grants the ``admin``
  role; it is the bootstrap credential used to mint tokens;
* an API token (``Authorization: Bearer agl_…`` or the ``x-agenticledger-token``
  header) grants the role it was created with.

Keys travel in headers only: a key in a query string is refused with a
401 that says so, because URLs land in logs and browser history. The
dashboard's live socket, which cannot set a header, uses a short-lived
single-use ticket from ``POST /api/ws/ticket``.

Tokens are random secrets shown once at creation; only their SHA-256 hash is
stored, so a database leak does not expose usable credentials. A token can be
revoked or given an expiry.

Roles are hierarchical:

    viewer  → read captured data (dashboard, API, export, MCP read tools)
    editor  → viewer + delete sessions
    admin   → editor + manage API tokens
    ingest  → proxy path only (a "team card": opens the relay, attributes the
              team, and can carry its own daily budget) — grants NO read access
"""

import hashlib
import os
import secrets
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

ROLE_VIEWER = "viewer"
ROLE_EDITOR = "editor"
ROLE_ADMIN = "admin"
ROLE_INGEST = "ingest"

# Higher number = more privilege. role_satisfies() uses this ordering; ingest
# sits at 0 so a team card satisfies no read/manage requirement.
_ROLE_LEVELS = {ROLE_INGEST: 0, ROLE_VIEWER: 1, ROLE_EDITOR: 2, ROLE_ADMIN: 3}

TOKEN_PREFIX = "agl_"


def secret_env(name: str) -> Optional[str]:
    """NAME from the environment, or the stripped contents of the file named
    by NAME_FILE — the Docker/Kubernetes secrets pattern, so keys never have
    to be typed on a command line and land in shell history."""
    val = os.environ.get(name)
    if val:
        if not val.strip():
            raise ValueError(f"{name} is blank.")
        return val
    path = os.environ.get(f"{name}_FILE")
    if path:
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ValueError(f"Could not read {name}_FILE.") from None
        if not value:
            raise ValueError(f"{name}_FILE is empty.")
        return value
    return None


def valid_role(role: str) -> bool:
    return role in _ROLE_LEVELS


def role_satisfies(have: Optional[str], need: str) -> bool:
    """True if a principal holding role ``have`` is allowed an action needing ``need``."""
    return _ROLE_LEVELS.get(have or "", 0) >= _ROLE_LEVELS.get(need, 99)


def hash_token(raw: str) -> str:
    """SHA-256 hex digest of a raw token — what gets stored and looked up."""
    return hashlib.sha256(raw.encode()).hexdigest()


def generate_token() -> tuple[str, str]:
    """Return (raw_token, token_hash). The raw token is shown to the user once."""
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return raw, hash_token(raw)


@dataclass
class Principal:
    """The authenticated identity for a request."""
    role: str
    source: str               # "open" | "master" | "token" | "sso"
    token_id: Optional[str] = None
    name: Optional[str] = None
    person_id: Optional[str] = None   # sso: the person row the identity provider vouched for
    signin_id: Optional[str] = None   # sso: the sign-in this request rode in on
    # The projects this person may see, from their groups; None means
    # unscoped (everything the role allows). Keys are always unscoped.
    projects: Optional[frozenset] = None


_DEFAULT_PORTS = {"http": 80, "https": 443}
# Sec-Fetch-Mode is not in this list: Node's built-in fetch sends it on
# every request, so it does not tell a web page from a program.
_BROWSER_HEADERS = ("origin", "referer", "sec-fetch-site")


def site_key(url: Optional[str]) -> Optional[tuple]:
    """(host, port) of an http(s) URL for same-site comparison, or None.

    The port is None when it is the default for the URL's own scheme, so
    ``https://ledger.example`` and ``https://ledger.example:443`` compare
    equal. The scheme itself is not part of the key: a reverse proxy that
    ends TLS hands the ledger plain http, and the page the browser loaded
    is still the same page.
    """
    try:
        parsed = urlsplit(url or "")
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").rstrip(".").lower()
    if parsed.scheme not in _DEFAULT_PORTS or not host:
        return None
    return host, None if port == _DEFAULT_PORTS[parsed.scheme] else port


def from_browser(headers) -> bool:
    """True when a request carries any header only a browser page sends."""
    return any(name in headers for name in _BROWSER_HEADERS)


def browser_origin_allowed(headers, own_sites) -> bool:
    """May a browser page that sent these headers talk to this ledger?

    ``own_sites`` holds the ``site_key`` of every address this ledger's own
    pages can be loaded from. Clients that are not browsers (curl, SDKs,
    hooks, MCP) send none of these headers and pass. A browser page passes
    only when every signal it sent says the page is the ledger's own.
    """
    if any(site not in ("same-origin", "none") for site in headers.getlist("sec-fetch-site")):
        return False
    origins = headers.getlist("origin")
    if origins:
        return len(origins) == 1 and site_key(origins[0]) in own_sites
    return all(site_key(value) in own_sites for value in headers.getlist("referer"))


def host_names_this_machine(host: Optional[str]) -> bool:
    """True when a Host header value names this machine by a loopback
    name: localhost, anything under .localhost, 127.0.0.0/8 or [::1], on
    any port. A page reached through DNS rebinding, and a visitor relayed
    by a reverse proxy on this machine, both carry some other name."""
    # One name and nothing else: no path or user marks, and no spaces or
    # commas, which urlsplit would otherwise read past.
    if not host or any(c in "@/?#," or c.isspace() for c in host):
        return False
    try:
        name = (urlsplit(f"//{host}").hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if name == "localhost" or name.endswith(".localhost"):
        return True
    import ipaddress
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def client_is_local(host: Optional[str]) -> bool:
    """True when a request's client address is this machine itself.

    The remote guard's question: loopback callers keep the zero-config open
    dashboard, anyone else must present a key. An absent address counts as
    local: it means an in-process caller (ASGI embedding), not a network
    peer; a real network peer always has an IP.
    """
    if not host:
        return True
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def bind_is_local(host: str) -> bool:
    """True when a server bound to ``host`` accepts connections from this
    machine alone, so no other device can reach it."""
    return client_is_local(host.strip().strip("[]") or "0.0.0.0")


def load_or_create_pairing_key(path) -> str:
    """The auto-generated PAIRING key remote dashboard visitors must present when no
    AGENTICLEDGER_API_KEY is configured. Created once, kept across restarts
    (a pairing link that changes every restart is a pairing link nobody
    trusts), stored raw and chmod 0600 like an SSH key — the pairing link
    needs the real value, so a hash-only store cannot serve here."""
    p = Path(path)
    # The file was born as remote.key; adopt an existing one under the new
    # name so the rename does not silently un-pair every device.
    legacy = p.with_name("remote.key")
    if not p.exists() and legacy.exists():
        with suppress(OSError):
            legacy.rename(p)
    try:
        existing = p.read_text().strip()
        if existing.startswith(TOKEN_PREFIX):
            return existing
    except OSError:
        pass
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(raw + "\n")
    with suppress(OSError):
        p.chmod(0o600)
    return raw
