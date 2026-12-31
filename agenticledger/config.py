"""
agenticledger.toml — one file instead of nine env vars in one command.

The proxy reads its settings from a TOML file at startup: the file named by
AGENTICLEDGER_CONFIG, else ./agenticledger.toml, else
~/.agenticledger/config.toml. Every value maps to the same environment
variable the proxy has always used, and a variable that is already set in
the environment ALWAYS wins — so Docker/Kubernetes deployments and one-off
`VAR=x agenticledger start` overrides keep working unchanged.

The database is the one setting that falls through: when the file in effect
does not set [proxy] db, the db named in ~/.agenticledger/config.toml is
used, so starting from a project folder never swaps the everyday ledger for
an empty default.

`agenticledger init` writes a fully commented template next to you.

Secrets: prefer the *_file keys — they point at a file whose contents are
the key (the Docker-secrets pattern), so nothing secret lives in the config
file or shell history.
"""

import json
import logging
import os
import shlex
import stat
import sys
from pathlib import Path
from typing import Any, Optional

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on 3.10 CI only
    import tomli as tomllib

logger = logging.getLogger("agenticledger.config")

# Names apply_config actually set (i.e. they came from the file, not the
# user's environment) — lets the settings page answer "where did this value
# come from?" instead of making the user guess.
applied_from_file: set[str] = set()

# Internal handoff from the background launcher to the proxy. Only variable
# names travel here. A named instance pins its own DB independently of TOML.
_FILE_KEYS = "_AGENTICLEDGER_FILE_KEYS"
_SERVICE_DB = "_AGENTICLEDGER_DEFAULT_DSN"

# What apply_config did in THIS process: whether it ran, and which file it
# read. The settings page reports these instead of searching the disk again
# at request time, so it names the file the proxy loaded at startup even if
# files were added or removed since.
load_attempted = False
loaded_path: Optional[Path] = None

# The one way to let other machines reach a native ledger, named wherever
# the ledger says it is listening on this machine only.
OPEN_TO_NETWORK = "agenticledger config set proxy.host 0.0.0.0"

DEFAULT_UPSTREAM_TIMEOUT = 600.0
MAX_UPSTREAM_TIMEOUT = 86400.0
UPSTREAM_TIMEOUT_RULE = "proxy.upstream_timeout must be a number of seconds from 1 to 86400"


def parse_upstream_timeout(value) -> "float | None":
    """The upstream timeout setting as seconds, or None when it is not a
    number from 1 second to 24 hours."""
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if 1 <= seconds <= MAX_UPSTREAM_TIMEOUT else None


def upstream_timeout_text(seconds: float) -> str:
    """The value as written to the config file and shown in Settings."""
    return str(int(seconds)) if seconds == int(seconds) else repr(seconds)


# config key → environment variable. The env pipeline stays the single
# source of truth; the file is just a friendlier way to fill it.
_KEY_MAP: dict[str, dict[str, str]] = {
    "proxy": {
        "port": "AGENTICLEDGER_PORT",
        "tenant": "AGENTICLEDGER_TENANT",
        "host": "AGENTICLEDGER_HOST",
        "upstream_url": "AGENTICLEDGER_UPSTREAM_URL",
        "bedrock_gateway_url": "AGENTICLEDGER_BEDROCK_GATEWAY_URL",
        "telemetry_calls": "AGENTICLEDGER_TELEMETRY_CALLS",
        "relay_max_bytes": "AGENTICLEDGER_RELAY_MAX_BYTES",
        "stream_usage": "AGENTICLEDGER_STREAM_USAGE",
        "upstream_timeout": "AGENTICLEDGER_UPSTREAM_TIMEOUT",
        "db": "AGENTICLEDGER_DSN",
        "completion_promise": "AGENTICLEDGER_COMPLETION_PROMISE",
    },
    "keys": {
        "api_key": "AGENTICLEDGER_API_KEY",
        "api_key_file": "AGENTICLEDGER_API_KEY_FILE",
        "ingest_key": "AGENTICLEDGER_INGEST_KEY",
        "ingest_key_file": "AGENTICLEDGER_INGEST_KEY_FILE",
    },
    "budgets": {
        "session": "AGENTICLEDGER_BUDGET_SESSION",
        "agent": "AGENTICLEDGER_BUDGET_AGENT",
        "daily": "AGENTICLEDGER_BUDGET_DAILY",
        "user": "AGENTICLEDGER_BUDGET_USER",
        "status": "AGENTICLEDGER_BUDGET_STATUS",
        "unpriced": "AGENTICLEDGER_BUDGET_UNPRICED",
        "action": "AGENTICLEDGER_BUDGET_ACTION",
    },
    "capture": {
        "level": "AGENTICLEDGER_CAPTURE_LEVEL",
        "redact": "AGENTICLEDGER_REDACT",
        "redact_patterns": "AGENTICLEDGER_REDACT_PATTERNS",
        "retention_days": "AGENTICLEDGER_RETENTION_DAYS",
        "async": "AGENTICLEDGER_ASYNC_CAPTURE",
    },
    "loops": {
        "action": "AGENTICLEDGER_LOOP_ACTION",
        "max_steps": "AGENTICLEDGER_LOOP_MAX_STEPS",
        "repeat_threshold": "AGENTICLEDGER_LOOP_REPEAT_THRESHOLD",
        "run_gap_seconds": "AGENTICLEDGER_LOOP_RUN_GAP_SECONDS",
    },
    "limits": {
        "rpm": "AGENTICLEDGER_RATE_LIMIT_RPM",
        "session_rpm": "AGENTICLEDGER_RATE_LIMIT_SESSION_RPM",
        "agent_rpm": "AGENTICLEDGER_RATE_LIMIT_AGENT_RPM",
        "user_rpm": "AGENTICLEDGER_RATE_LIMIT_USER_RPM",
    },
    "policy": {
        "allow_models": "AGENTICLEDGER_ALLOW_MODELS",
        "deny_models": "AGENTICLEDGER_DENY_MODELS",
        "allow_providers": "AGENTICLEDGER_ALLOW_PROVIDERS",
        "deny_providers": "AGENTICLEDGER_DENY_PROVIDERS",
    },
    "alerts": {
        "webhook_url": "AGENTICLEDGER_ALERT_WEBHOOK_URL",
        "format": "AGENTICLEDGER_ALERT_FORMAT",
        "pagerduty_key": "AGENTICLEDGER_ALERT_PAGERDUTY_KEY",
        "pagerduty_key_file": "AGENTICLEDGER_ALERT_PAGERDUTY_KEY_FILE",
        "public_url": "AGENTICLEDGER_PUBLIC_URL",
        "cost_per_call": "AGENTICLEDGER_ALERT_COST_PER_CALL",
        "latency_ms": "AGENTICLEDGER_ALERT_LATENCY_MS",
        "error_rate": "AGENTICLEDGER_ALERT_ERROR_RATE",
        "daily_spend": "AGENTICLEDGER_ALERT_DAILY_SPEND",
        "digest_hour": "AGENTICLEDGER_DIGEST_HOUR",
    },
    "auth": {
        "oidc_issuer": "AGENTICLEDGER_OIDC_ISSUER",
        "oidc_client_id": "AGENTICLEDGER_OIDC_CLIENT_ID",
        "oidc_client_secret": "AGENTICLEDGER_OIDC_CLIENT_SECRET",
        "oidc_client_secret_file": "AGENTICLEDGER_OIDC_CLIENT_SECRET_FILE",
        "oidc_role_map": "AGENTICLEDGER_OIDC_ROLE_MAP",
        "oidc_scope_map": "AGENTICLEDGER_OIDC_SCOPE_MAP",
        "personal_keys": "AGENTICLEDGER_PERSONAL_KEYS",
        "members_see": "AGENTICLEDGER_MEMBERS_SEE",
        "invites": "AGENTICLEDGER_INVITES",
        "google_client_id": "AGENTICLEDGER_GOOGLE_CLIENT_ID",
        "google_client_secret": "AGENTICLEDGER_GOOGLE_CLIENT_SECRET",
        "google_client_secret_file": "AGENTICLEDGER_GOOGLE_CLIENT_SECRET_FILE",
        "github_client_id": "AGENTICLEDGER_GITHUB_CLIENT_ID",
        "github_client_secret": "AGENTICLEDGER_GITHUB_CLIENT_SECRET",
        "github_client_secret_file": "AGENTICLEDGER_GITHUB_CLIENT_SECRET_FILE",
        "oidc_groups_claim": "AGENTICLEDGER_OIDC_GROUPS_CLAIM",
        "oidc_scopes": "AGENTICLEDGER_OIDC_SCOPES",
        "oidc_provider_name": "AGENTICLEDGER_OIDC_PROVIDER_NAME",
        "session_idle_hours": "AGENTICLEDGER_SESSION_IDLE_HOURS",
        "session_max_hours": "AGENTICLEDGER_SESSION_MAX_HOURS",
    },
    "audit": {
        "enabled": "AGENTICLEDGER_AUDIT_LOG",
        "strict": "AGENTICLEDGER_AUDIT_STRICT",
        "hmac_key": "AGENTICLEDGER_AUDIT_HMAC_KEY",
        "hmac_key_file": "AGENTICLEDGER_AUDIT_HMAC_KEY_FILE",
        "stdout": "AGENTICLEDGER_AUDIT_STDOUT",
    },
    "replay": {
        "api_key": "AGENTICLEDGER_REPLAY_API_KEY",
        "api_key_file": "AGENTICLEDGER_REPLAY_API_KEY_FILE",
        "openai_url": "AGENTICLEDGER_REPLAY_OPENAI_URL",
        "openai_key": "AGENTICLEDGER_REPLAY_OPENAI_KEY",
        "openai_key_file": "AGENTICLEDGER_REPLAY_OPENAI_KEY_FILE",
        "anthropic_url": "AGENTICLEDGER_REPLAY_ANTHROPIC_URL",
        "anthropic_key": "AGENTICLEDGER_REPLAY_ANTHROPIC_KEY",
        "anthropic_key_file": "AGENTICLEDGER_REPLAY_ANTHROPIC_KEY_FILE",
    },
}

TEMPLATE = '''\
# Agentic Ledger configuration.
#
# Uncomment what you need; everything commented out keeps its default.
# Environment variables with the same meaning always win over this file,
# so container deployments are unaffected. Start the proxy with
# `agenticledger start` (background) or `agenticledger serve` (foreground).

[proxy]
# port = 8000
# upstream_url = "https://api.openai.com"   # or https://api.anthropic.com, or LM Studio
# bedrock_gateway_url = "https://bedrock-gateway.company.example"   # Bedrock through your gateway, forwarded as sent
# telemetry_calls = true     # record Claude Code's telemetry as calls when the proxy cannot be in the path
# stream_usage = "off"       # "off": send streamed chat calls exactly as sent. "keep": ask for usage and relay the usage event too
# upstream_timeout = 600    # seconds the ledger waits while a model server sends nothing; raise it for long reasoning calls
# db = "sqlite:///agenticledger.db"         # or postgresql://...
# completion_promise = "COMPLETE"           # lets loops declare victory

[keys]
# Prefer *_file: the file's contents are the key, so no secret lives here.
# api_key_file = "~/.agenticledger/api.key"      # dashboard/admin access
# ingest_key_file = "~/.agenticledger/ingest.key"  # closes the open relay

[budgets]
# daily = 25.0        # whole-ledger daily ceiling, USD
# session = 5.0       # per-session ceiling
# user = 10.0         # per-user daily ceiling
# status = 429        # or 402 — HTTP answer when a wall blocks a call
# unpriced = "allow"  # or "refuse": a model with no price cannot be counted
# action = "block"    # or "warn" | "both": what a breached budget does

[capture]
# level = "full"              # or "metadata": no prompts, responses or tools at rest
# redact = "all"              # or a list: email,ssn,credit_card,ip,api_key
# retention_days = 30         # purge captured calls older than this
# async = false               # true: capture off the request path, bounded queue

[loops]
# action = "warn"             # or "block" | "off": what a stuck loop does
# max_steps = 50              # flag (and in block mode stop) threads past this
# repeat_threshold = 3        # identical tool calls in a row before a flag
# run_gap_seconds = 900       # how long a quiet loop still counts as the same run

[limits]
# rpm = 600                   # requests per minute, whole ledger
# session_rpm = 20            # per session_id
# agent_rpm = 60              # per agent_name
# user_rpm = 60               # per user_id

[policy]
# Allow and deny lists for models and providers. Refuse only: a call that
# fails a rule is turned away with the rule named, and recorded. Deny wins;
# an allow list that exists admits only what it names. Team cards can carry
# their own lists (POST /api/tokens) and can only narrow these.
# allow_models = ["claude-*", "gpt-4o*"]   # globs, case-insensitive
# deny_models = ["*-preview"]
# allow_providers = ["anthropic", "openai"]
# deny_providers = []

[alerts]
# Where notifications go. Slack, Discord and PagerDuty webhooks are
# recognised from the URL and get their native shape; anything else gets
# plain JSON. Retried with backoff, deduplicated, recorded on the Settings page.
# webhook_url = "https://hooks.slack.com/services/..."
# format = "auto"                                   # or generic | slack | discord | pagerduty
# pagerduty_key_file = "~/.agenticledger/pagerduty.key"   # Events v2 integration key
# public_url = "https://ledger.example.com"         # so each notification links to its run
# cost_per_call = 0.10                              # thresholds, USD / ms / 0..1
# latency_ms = 20000
# error_rate = 0.5
# daily_spend = 50.0
# digest_hour = 8                                   # UTC hour for the daily digest

[auth]
# Sign in with your identity provider (OpenID Connect, code flow with PKCE).
# Groups map to the ledger's roles; a person whose groups map to nothing is
# refused. `agenticledger idp` runs a test provider for trying this locally.
# oidc_issuer = "https://your-org.okta.com"
# oidc_client_id = "0oa..."
# oidc_client_secret_file = "~/.agenticledger/oidc.secret"   # omit for a public client
# oidc_role_map = "ledger-admins=admin,ledger-editors=editor,ledger-viewers=viewer"
# oidc_scope_map = "team-alpha=alpha,team-alpha=alpha-infra"   # a group sees only these projects
# oidc_groups_claim = "groups"
# oidc_provider_name = "Okta"          # what the sign-in button says
# No company sign-in? Invite people from Settings, and let them use their own account.
# github_client_id = "Ov23..."
# github_client_secret_file = "~/.agenticledger/github.secret"
# google_client_id = "....apps.googleusercontent.com"
# google_client_secret_file = "~/.agenticledger/google.secret"
# invites = "on"                       # the default when no oidc_issuer is set
# session_idle_hours = 12
# session_max_hours = 168
# The redirect back from the provider uses alerts.public_url.

[audit]
# The trail of who viewed, exported, deleted or changed what. Rows are
# hash-chained; GET /api/audit/verify names the first break.
# strict = false                                  # true: refuse what cannot be recorded
# hmac_key_file = "~/.agenticledger/audit.key"    # keys the chain (HMAC-SHA256)
# stdout = false                                  # one JSON line per row for log scrapers

[replay]
# Same-provider replay through the proxy's own upstream:
# api_key_file = "~/.agenticledger/replay.key"
# Cross-provider / free local replay (LM Studio):
# openai_url = "http://localhost:1234"
# openai_key = "lm-studio"

# Keep secrets out of model calls. The provider sees a stand-in, and the agent
# gets the real value back in the answer. See docs/guardrails.md.
# [guardrails]
# mode = "enforce"                                # or "observe": only report what would be masked
# sensitive = "mask"                              # or "block": refuse the call. "allow" switches it off
# categories = ["api_key", "private_key", "credit_card", "ssn"]   # also: email, ip
# patterns = { customer_id = "CUST-[0-9]{6}" }    # your own, as regular expressions
# deny = ["project aurora"]                       # a call with one of these terms is refused
# tool_results = "mask"                           # answers from tool servers: mask, block or allow
# tool_arguments = "allow"                        # or "block": refuse a tool call that carries a secret
# injection = "flag"                              # text in a tool's answer that gives the model orders

# Optional agent gateway. See docs/agent-governance.md.
# [agents.servers.orders]
# url = "https://orders.example.org/mcp"
# key_env = "AGENTICLEDGER_AGENT_SECRET_ORDERS"
# [agents.identities.support]
# tools = ["orders/lookup"]
#
# Turn MCP settings you already have into this section:
#   agenticledger agents import .mcp.json --discover
#
# A tool server the ledger starts itself. It does not inherit the ledger's keys.
# [agents.servers.notes]
# command = ["npx", "-y", "some-notes-server"]
# env = { NOTES_TOKEN = "$AGENTICLEDGER_AGENT_SECRET_NOTES" }
#
# A web API with an OpenAPI file, as tools.
# [agents.servers.billing]
# url = "https://billing.example.org/api"
# openapi = "/etc/agenticledger/billing.json"
# key_env = "AGENTICLEDGER_AGENT_SECRET_BILLING"
# key_header = "X-Api-Key"                        # leave out for a bearer key
#
# Hold back a tool whose definition changed until you accept it: warn, block or off.
# [agents]
# pin_tools = "block"
#
# How often a tool may be called, and how often with the same arguments in 10 minutes.
# [[agents.limits]]
# tool = "orders/refund"
# per_hour = 10
# repeats = 3
#
# A tool server on the private network that keeps a session between calls,
# such as a browser tool. Every call in a session is still checked.
# [agents.servers.browser]
# url = "http://browser:8931/mcp"
# local = true
# sessions = true
# session_minutes = 15                            # closed after this long unused, 1 to 1440
# timeout_seconds = 120                           # one call's limit, 1 to 600
#
# Entitlements by role and attribute, written in Cedar. Needs the policy
# extra: pip install 'agentic-ledger[policy]'. With a policy file the lists
# above are removed: the file decides. "log_only" tries the file while the
# lists still decide. Check a file with: agenticledger agents check-policy
# [agents]
# roles = ["order-reader", "refunder"]
# policy_file = "/etc/agenticledger/agents.cedar"
# policy_mode = "enforce"                         # or "log_only"
# [agents.attributes]
# environment = "string"                          # string, number, boolean or strings
# [agents.issuers.team]                           # an identity service whose tokens are accepted
# issuer = "https://identity.example.org"
# audience = "https://ledger.example.org/agents"
# keys_file = "/etc/agenticledger/team-keys.json" # or keys_url = "https://.../jwks.json"

# Optional shared budgets and approval rules. See docs/enterprise-governance.md.
# [governance]
# shared_budgets = true
# approval_minutes = 15
# [[governance.rules]]
# name = "Review production tools"
# effect = "approve"
# environment = "production"
# tools = true

# Optional model routing. See docs/intelligent-gateway.md for fallback and cache rules.
# [[gateway.routes]]
# provider = "openai"
# model = "support-auto"
# targets = { "gpt-4o-mini" = 1 }

[env]
# Escape hatch: any other AGENTICLEDGER_* variable, verbatim.
# AGENTICLEDGER_RETENTION_DAYS = "30"
'''


def _home_config() -> Path:
    return Path.home() / ".agenticledger" / "config.toml"


def find_config(explicit: Optional[str] = None) -> Optional[Path]:
    """The config file in effect as an ABSOLUTE path, or None. Order:
    AGENTICLEDGER_CONFIG, ./agenticledger.toml, ~/.agenticledger/config.toml.

    Absolute because two shells in different directories can resolve the
    cwd candidate to two different files; a bare "agenticledger.toml" in
    output let an operator edit one file while the proxy read another."""
    requested = explicit or os.environ.get("AGENTICLEDGER_CONFIG")
    if requested and not Path(requested).expanduser().is_file():
        raise SystemExit(f"Configured ledger file does not exist: {requested}")
    candidates = [
        requested,
        "agenticledger.toml",
        _home_config(),
    ]
    for cand in candidates:
        if cand and Path(cand).expanduser().is_file():
            return Path(cand).expanduser().resolve()
    return None


_SQLITE = "sqlite:///"

# One sentence about a database choice the user should know about, waiting
# to be shown. Set only when apply_config takes the db from a file, and
# shown once by whoever opens the database (database_dsn, or `start`).
_db_note: Optional[str] = None
# The config file and the relative db value in it that apply_config took
# the database from. `start` records the file it settled on for this pair.
_db_origin: Optional[tuple[str, str]] = None


class _DbChoice:
    """What reading a config file's db found out, for the caller to keep."""
    note: Optional[str] = None
    origin: Optional[tuple[str, str]] = None


def _sqlite_file(dsn: str) -> Optional[Path]:
    """The file a SQLite DSN names, or None (in-memory, Postgres)."""
    if not dsn.startswith(_SQLITE) or dsn[len(_SQLITE):] in ("", ":memory:"):
        return None
    return Path(dsn[len(_SQLITE):]).expanduser()


def _absolute_sqlite(dsn: str, base: Path) -> str:
    """A SQLite DSN with its path made absolute against base. Anything else
    is returned unchanged."""
    path = _sqlite_file(dsn)
    if path is None:
        return dsn
    return _SQLITE + str(path if path.is_absolute() else (base / path).resolve())


def _pin_command(db: Path, source: Optional[Path] = None) -> str:
    """The exact command that sets db, as an absolute path, in source (or,
    without one, in the config file in effect for the current folder)."""
    command = f"agenticledger config set proxy.db {shlex.quote(_SQLITE + str(db))}"
    if source is not None:
        # The file a plain `config set` would edit when the command is
        # pasted later: AGENTICLEDGER_CONFIG may be set for this one
        # command only, so it is left out of the comparison.
        in_effect = next((Path(c).expanduser().resolve() for c in ("agenticledger.toml", _home_config())
                          if Path(c).expanduser().is_file()), None)
        if in_effect != source:
            # `config set` edits the file in effect here, which is another one.
            command = f"AGENTICLEDGER_CONFIG={shlex.quote(str(source))} {command}"
    return command


def _db_record_file() -> Path:
    return Path.home() / ".agenticledger" / "proxy.database"


def _recorded_db(source: Path, value: str) -> Optional[Path]:
    """The database file the everyday ledger was last started with for this
    exact setting (this config file, this relative value), if it still
    exists. A record made for another file or value says nothing."""
    try:
        record = json.loads(_db_record_file().read_text(encoding="utf-8"))
        if record.get("source") != str(source) or record.get("value") != value:
            return None
        path = _sqlite_file(str(record.get("dsn") or ""))
    except (OSError, ValueError, AttributeError):
        return None
    return path if path is not None and path.is_absolute() and path.is_file() else None


def record_database(dsn: str) -> None:
    """Called by `agenticledger start` for the everyday ledger: remember
    which file a relative db in a config file was settled on, so commands
    run later from any folder open the same one."""
    if _db_origin is None or "AGENTICLEDGER_DSN" not in applied_from_file:
        return
    try:
        target = _db_record_file()
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_text(json.dumps(
            {"source": _db_origin[0], "value": _db_origin[1], "dsn": dsn}), encoding="utf-8")
    except OSError:
        pass  # without the record a later command falls back to the file's own folder


def _file_db(value: str, source: Path, choice: _DbChoice, in_effect: bool) -> str:
    """A config file's db as an absolute DSN.

    A relative path belongs to the file that names it, so every command
    agrees wherever it runs. Older versions resolved it against the folder
    the proxy was started from, so an existing database is never traded for
    a different or empty file:

    - the file the ledger was last started with for this setting stays in
      use, from every folder;
    - before any such start, for the file in effect (the one older versions
      read), a database that exists in the current folder stays in use.

    Either way the note says so and gives the command that pins it."""
    path = _sqlite_file(value)
    if path is None or path.is_absolute():
        return _absolute_sqlite(value, source.parent)
    choice.origin = (str(source), value)
    pinned = (source.parent / path).resolve()
    kept = _recorded_db(source, value)
    recorded = kept is not None
    why = "the database the ledger was last started with"
    if kept is None and in_effect:
        kept = (Path.cwd() / path).resolve()
        why = "the existing database in this folder"
    # A database of the same name in this folder that is not the one in
    # use (the ledger was once started from another folder): say so.
    here = (Path.cwd() / path).resolve() if recorded and in_effect else None
    if here is not None and (here in (kept, pinned) or not here.is_file()):
        here = None
    if kept is None or kept == pinned or not kept.is_file():
        if here is not None:
            choice.note = (
                f"{source} names its database as a relative path ({value}). Using {pinned}, "
                f"{why}. {here}, in this folder, also exists and is not in use. "
                f"To switch to it, run: {_pin_command(here, source)}  "
                f"To keep the current one, run: {_pin_command(pinned, source)}")
        return _SQLITE + str(pinned)
    other = f" {pinned} also exists and is not in use." if pinned.is_file() else ""
    if here is not None:
        other += f" {here}, in this folder, also exists and is not in use."
    choice.note = (
        f"{source} names its database as a relative path ({value}). Using {kept}, "
        f"{why}.{other} To make this choice permanent, run: "
        f"{_pin_command(kept, source)}")
    return _SQLITE + str(kept)


def _never_used(db: Path) -> bool:
    """True only when db is certainly a ledger database nothing was ever
    recorded in: an empty file, or the tables with no rows. Any doubt (not
    readable, locked, not a database) counts as used."""
    import sqlite3
    try:
        if db.stat().st_size == 0:
            return True
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=1)
        try:
            # Every table counts: hook events, labels and settings are
            # records too, not only model calls.
            tables = [name for (name,) in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%'")]
            return not any(
                con.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()
                for table in tables)
        finally:
            con.close()
    except Exception:
        return False


def take_db_note() -> Optional[str]:
    """The pending database note, handed out once."""
    global _db_note
    note, _db_note = _db_note, None
    return note


def database_dsn() -> str:
    """The database this process uses, as an absolute DSN.

    AGENTICLEDGER_DSN (the shell's, or the config file's via apply_config)
    wins; a relative path in it is relative to the current folder, as in
    any shell command. With no database named anywhere the default is
    ~/.agenticledger/agenticledger.db, the same file `agenticledger start`
    uses, unless that file does not exist yet, or holds no records, and
    this folder holds the agenticledger.db older versions wrote: an
    existing database is not left behind for a new empty one."""
    note = take_db_note()
    if note:
        logger.warning(note)
    named = os.environ.get("AGENTICLEDGER_DSN")
    if named:
        return _absolute_sqlite(named, Path.cwd())
    state = Path.home() / ".agenticledger"
    default = (state / "agenticledger.db").resolve()
    local = Path("agenticledger.db").resolve()
    if local.is_file() and local != default:
        pin = _pin_command(local)
        # A home database nothing was recorded in (a command that only
        # reads, such as `mcp`, creates one) does not displace this one.
        if not default.exists() or _never_used(default):
            logger.warning(
                "No database is configured. Using the existing one in this folder, %s. "
                "To use it from every folder, run: %s", local, pin)
            return _SQLITE + str(local)
        logger.warning(
            "Using %s. The agenticledger.db in this folder is not in use. "
            "To use it for one command, start that command with "
            "AGENTICLEDGER_DSN=sqlite:///agenticledger.db. To make it the ledger "
            "for every folder, run: %s", default, pin)
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        # No usable home folder (a service account, a read-only container
        # user). The ledger still starts, in this folder, and says so.
        logger.warning(
            "Cannot create %s (%s). Using %s instead. To choose the database "
            "yourself, set AGENTICLEDGER_DSN.", state, exc.strerror or exc, local)
        return _SQLITE + str(local)
    return _SQLITE + str(default)


def database_label(dsn: str) -> str:
    """Keep credentials and connection parameters out of startup diagnostics."""
    return dsn if dsn.startswith("sqlite:///") else "PostgreSQL"


def _read_file(path: Path, choice: _DbChoice, in_effect: bool) -> dict[str, str]:
    """One config file's settings as environment values. choice collects
    what the caller should know about the database; in_effect says this is
    the file older versions read from this folder (see _file_db)."""
    values: dict[str, str] = {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"Could not read {path}: {exc}") from None
    for section, keys in data.items():
        if section in ("gateway", "managed_gateway", "governance", "agents", "billing", "guardrails"):
            # Keep ordered rules and integer weights intact across restarts.
            values["AGENTICLEDGER_" + section.upper()] = json.dumps(keys)
            continue
        if not isinstance(keys, dict):
            logger.warning("%s: top-level key %r ignored (expected a [section])", path, section)
            continue
        for key, value in keys.items():
            env_name = _KEY_MAP.get(section, {}).get(key)
            if env_name is None and section == "env":
                env_name = key
                if not env_name.startswith("AGENTICLEDGER_"):
                    logger.warning("%s: [env] %r ignored (only AGENTICLEDGER_* allowed)", path, key)
                    continue
            if env_name is None:
                logger.warning("%s: unknown key [%s] %s ignored", path, section, key)
                continue
            if key.endswith("_file") or key.endswith("_FILE"):
                value = str(Path(str(value)).expanduser())
            if env_name == "AGENTICLEDGER_DSN":
                if env_name in values:
                    continue
                value = _file_db(str(value), path, choice, in_effect)
            values.setdefault(env_name, _plain(value))
    return values


def _file_values(path: Optional[Path], choice: Optional[_DbChoice] = None) -> dict[str, str]:
    """Resolve file settings without mutating the running process.

    The file in effect supplies every setting. The database alone falls
    back to ~/.agenticledger/config.toml when that file does not name one:
    a project file that only sets, say, an upstream must not move the
    ledger to an empty default database."""
    if path is None:
        return {}
    choice = choice or _DbChoice()
    values = _read_file(path, choice, True)
    home = _home_config()
    if "AGENTICLEDGER_DSN" not in values and home.is_file() and home.resolve() != path:
        # Older versions never read this file from here, so there is no
        # earlier choice tied to this folder to keep.
        try:
            home_db = _read_file(home.resolve(), choice, False).get("AGENTICLEDGER_DSN")
        except SystemExit as exc:
            raise SystemExit(
                f"{exc} (This file is read for its database setting, because "
                f"{path} does not set one.)") from None
        if home_db:
            values["AGENTICLEDGER_DSN"] = home_db
    return values


def apply_config(explicit: Optional[str] = None) -> Optional[Path]:
    """Load the config file, preserving explicit environment overrides."""
    global load_attempted, loaded_path, _db_note, _db_origin
    applied_from_file.update(os.environ.pop(_FILE_KEYS, "").split())
    named = os.environ.get("AGENTICLEDGER_DSN")
    if named:
        # A relative path typed in the shell means this folder. Settle it
        # now, so the background proxy and a later restart keep the file.
        os.environ["AGENTICLEDGER_DSN"] = _absolute_sqlite(named, Path.cwd())
    path = find_config(explicit)
    load_attempted = True
    loaded_path = path
    choice = _DbChoice()
    fresh = set()
    for name, value in _file_values(path, choice).items():
        if name not in os.environ:
            os.environ[name] = value
            applied_from_file.add(name)
            fresh.add(name)
            if name == "AGENTICLEDGER_DSN":
                _db_note, _db_origin = choice.note, choice.origin
    # Prices are read when the pricing module loads, which at startup is
    # before this file is read. Read the overrides the file just named.
    pricing = sys.modules.get("agenticledger.proxy.pricing")
    if pricing is not None and fresh & {"AGENTICLEDGER_PRICING", "AGENTICLEDGER_PRICING_FILE"}:
        pricing._load_overrides()
    return path


def agent_settings() -> Optional[str]:
    """The [agents] settings as the file has them now. A value set in the environment still wins."""
    name = "AGENTICLEDGER_AGENTS"
    if name in os.environ and name not in applied_from_file:
        return os.environ[name] or None
    path = loaded_path or find_config()
    if path is None:
        return None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not read {path}: {exc}") from None
    return json.dumps(data["agents"]) if "agents" in data else None


def restart_environment() -> dict[str, str]:
    """Rebuild file settings before exec, including those read during imports."""
    env = {key: value for key, value in os.environ.items() if key not in applied_from_file}
    # An ordinary background instance has a fallback DB, not a shell override.
    if _SERVICE_DB in env:
        env.pop("AGENTICLEDGER_DSN", None)
    values = _file_values(find_config())
    env[_FILE_KEYS] = " ".join(sorted(values.keys() - env.keys()))
    for key, value in values.items():
        env.setdefault(key, value)
    if _SERVICE_DB in env:
        env.setdefault("AGENTICLEDGER_DSN", env[_SERVICE_DB])
    return env


def _plain(value: Any) -> str:
    """TOML value → the string the env pipeline expects."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, list):
        # A list of patterns becomes the comma-separated form the env takes.
        return ",".join(str(v).strip() for v in value if str(v).strip())
    if isinstance(value, float) and value == int(value):
        return str(value)  # keep 25.0 as-is; float parsers accept it
    return str(value)


def _split_key(dotted: str) -> tuple[str, str]:
    if "." not in dotted:
        raise SystemExit(
            f"Use section.key — e.g. proxy.upstream_url, not {dotted!r}.\n"
            f"Known sections: {', '.join(_KEY_MAP)}")
    section, _, key = dotted.partition(".")
    if section not in _KEY_MAP and section != "env":
        raise SystemExit(f"Unknown section {section!r}. "
                         f"Known sections: {', '.join(_KEY_MAP)}, env")
    if section != "env" and key not in _KEY_MAP[section]:
        known = ", ".join(_KEY_MAP[section])
        raise SystemExit(f"Unknown key {key!r} in [{section}]. Known: {known}")
    return section, key


def _toml_value(raw: str) -> str:
    """Render a shell-supplied value as TOML: numbers and booleans bare,
    everything else quoted."""
    low = raw.strip().lower()
    if low in ("true", "false"):
        return low
    try:
        float(raw)
        return raw.strip()
    except ValueError:
        return '"' + raw.replace('\\', '\\\\').replace('"', '\\"') + '"'


def set_value(dotted: str, value: Optional[str], path: Optional[str] = None) -> Path:
    """Set (or with value=None, comment out) one key, editing the file in
    place so the template's comments survive — a commented-out line for the
    same key is uncommented and reused rather than duplicated.

    When no config file exists anywhere, the new file is created at
    ~/.agenticledger/config.toml, the path every directory falls back to.
    Creating ./agenticledger.toml here instead would bring cwd-dependence
    back: a later `config set` or service start from another folder would
    resolve a different file. An existing ./agenticledger.toml is an
    explicit choice and keeps being edited in place."""
    section, key = _split_key(dotted)
    if (section, key) == ("proxy", "upstream_timeout") and value is not None:
        # Checked here so the command line and Settings share one rule, and
        # written in one plain form the config file always reads back.
        seconds = parse_upstream_timeout(value)
        if seconds is None:
            raise SystemExit(f"{UPSTREAM_TIMEOUT_RULE}, not {value!r}.")
        value = upstream_timeout_text(seconds)
    target = Path(path).expanduser() if path else (
        find_config() or Path.home() / ".agenticledger" / "config.toml")
    target = target.resolve()
    if not target.is_file():
        init_config(str(target))
    lines = target.read_text(encoding="utf-8").splitlines()

    new_line = f"{key} = {_toml_value(value)}" if value is not None else None
    in_section = False
    section_start = -1
    last_in_section = -1
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == f"[{section}]"
            if in_section:
                section_start = i
            continue
        if not in_section:
            continue
        last_in_section = i
        # Match the key whether it is live or still commented out.
        bare = stripped.lstrip("#").strip()
        if bare.split("=")[0].strip() == key:
            if new_line is None:
                lines[i] = f"# {bare}" if not stripped.startswith("#") else line
            else:
                lines[i] = new_line
            target.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return target

    if new_line is None:
        return target  # nothing to unset
    if section_start < 0:
        lines += ["", f"[{section}]", new_line]
    else:
        insert_at = (last_in_section + 1) if last_in_section > section_start else (section_start + 1)
        lines.insert(insert_at, new_line)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def get_value(dotted: str, path: Optional[str] = None) -> Optional[str]:
    """The value currently in the file (not the effective value — the
    settings page and `status` speak for what is actually running)."""
    section, key = _split_key(dotted)
    target = Path(path).expanduser().resolve() if path else find_config()
    if target is None or not target.is_file():
        return None
    data = tomllib.loads(target.read_text(encoding="utf-8"))
    val = (data.get(section) or {}).get(key)
    return None if val is None else str(val)


def init_config(path: str = "agenticledger.toml") -> Path:
    """Write the commented template. Refuses to overwrite an existing file."""
    target = Path(path).expanduser().resolve()
    if target.exists():
        raise SystemExit(f"{target} already exists — not overwriting it.")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(TEMPLATE, encoding="utf-8")
    with os.fdopen(os.open(target, os.O_RDONLY), "r"):
        pass  # ensure it landed
    os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)  # 600: it may hold budgets/paths
    return target
