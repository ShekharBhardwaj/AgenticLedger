"""
Agentic Ledger proxy — sits between the agent and LiteLLM (or any OpenAI-compatible
upstream).

Intercepts POST /v1/chat/completions and POST /v1/messages, assigns an action_id,
normalizes to canonical schema, stores to SQLite or Postgres, then returns the
upstream response unmodified — including full streaming support.

Caller-supplied headers (all optional):
    x-agenticledger-session-id       Group calls into a run
    x-agenticledger-user-id          End user who triggered this
    x-agenticledger-agent-name       Which agent made this call
    x-agenticledger-app-id           Which application
    x-agenticledger-parent-action-id Parent in the call graph
    x-agenticledger-environment      prod / staging / development (default)
    x-agenticledger-handoff-from     Agent handing off control
    x-agenticledger-handoff-to       Agent receiving control
    x-agenticledger-framework        Framework making the call (else fingerprinted)
    x-agenticledger-run-id           Loop run grouping (else inferred for fresh-context loops)
    x-agenticledger-iteration        Iteration within the run

Endpoints:
    GET  /                             Dashboard (live via WebSocket)
    GET  /api/sessions                 List recent sessions
    GET  /api/runs                     List loop runs (explicit or inferred)
    GET  /api/reports?days=N           Spend insights: daily trend, model mix, cache savings
    GET  /api/reports.csv?days=N       Model spend insights as CSV
    GET  /api/search?q=...             Full-text search across calls
    POST /v1/traces                    OTLP/HTTP ingest (JSON + protobuf) — GenAI spans
    GET  /explain/{action_id}          Single captured call
    GET  /session/{session_id}         All calls in a run, ordered by time
    GET  /export/{session_id}          JSON compliance export
    GET  /export/{session_id}/report   Printable HTML audit report
    WS   /ws                           Live event stream (new calls as they happen)
    POST /mcp                          MCP tool server

Or via CLI:
    python -m agenticledger.proxy
"""

import asyncio
import csv
import datetime
import functools
import hashlib
import hmac
import html as _htmllib
import io
import json
import logging
import math
import os
import re
import secrets
import sys
import time
import uuid
from collections import Counter
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Callable, Optional
from urllib.parse import quote, urlparse

import httpx2 as httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)

from ..config import (
    DEFAULT_UPSTREAM_TIMEOUT,
    UPSTREAM_TIMEOUT_RULE,
    parse_upstream_timeout,
    upstream_timeout_text,
)
from . import (
    bulk_replay,
    comparisons,
    joining,
    optimization,
    people,
    providers,
    regression,
    reviews,
)
from .agents import PREFIX as AGENT_PREFIX
from .agents import AgentGateway
from .alerts import AlertConfig, check_and_fire
from .attribution import AttributionResolver
from .auth import (
    ROLE_ADMIN,
    ROLE_EDITOR,
    ROLE_INGEST,
    ROLE_VIEWER,
    Principal,
    bind_is_local,
    browser_origin_allowed,
    client_is_local,
    from_browser,
    generate_token,
    hash_token,
    host_names_this_machine,
    load_or_create_pairing_key,
    role_satisfies,
    secret_env,
    site_key,
    valid_role,
)
from .bedrock_auth import BedrockSigner
from .datasets import dataset_payload, install_datasets
from .detect import detect_agent
from .evaluation import evaluate_replay
from .export import build_export, render_html_report
from .gateway import Gateway
from .gateway_admin import GatewayAdmin
from .gateway_cache import cached_response
from .governance import HEADER as APPROVAL_HEADER
from .governance import Governance
from .governance_store import Conflict as ApprovalConflict
from .history import Cursor, History
from .hooks_ingest import event_from_hook
from .loops import (
    DEFAULT_REPEAT_THRESHOLD,
    DEFAULT_RUN_GAP_SECONDS,
    LoopTracker,
    is_utility_call,
)
from .loops import (
    end_marker_holds as _end_marker_holds,
)
from .loops import (
    with_run_status as _with_run_status,
)
from .marks import LABEL_COLORS, LABEL_ICONS
from .mcp import handle_mcp
from .normalize import (
    CanonicalRequest,
    CanonicalResponse,
    content_text,
    normalize_request,
    normalize_response,
    system_text,
)
from .notify import Notifier, NotifyConfig
from .oidc import OIDCClient, OIDCConfig, OIDCError, display_name, pkce_pair, signin_row
from .otel import emit_audit_log, emit_span
from .otlp_ingest import decode_protobuf as decode_otlp_protobuf
from .otlp_ingest import extract_api_requests as extract_otlp_api_requests
from .otlp_ingest import extract_calls as extract_otlp_calls
from .otlp_ingest import extract_spans as extract_otlp_spans
from .otlp_ingest import extract_tool_events as extract_otlp_tool_events
from .platform_admin import Platform
from .policy import LIST_FIELDS, Policy, check_policies, parse_list, refusal_type
from .pricing import infer_provider
from .providers.openai import UsageChunkFilter, stream_usage_mode, with_stream_usage
from .ratelimit import RateLimitConfig, RateLimiter
from .redact import (
    Redactor,
    apply_capture_policy,
    apply_event_policy,
    apply_tool_execution_policy,
    captured_error,
    normalize_capture_level,
)
from .replay import (
    STOPPED_REPLAY,
    NotTranslatable,
    build_cross_request,
    build_replay_request,
    finish_replay,
    legacy_replay,
    rebuild_replay,
    replay_auth_headers,
    replay_step,
    replayable_reason,
)
from .reports import add_cache_savings, build_report, digest_text, estimate_whatif
from .reservations import (
    Reservation,
    ReservationLedger,
    estimate_call_cost,
    estimate_missing_usage_cost,
    release_reservation,
)
from .shield import Blocked, Restorer, Shield
from .signin_page import signin_page
from .steps import build_steps
from .store import Store
from .stream import (
    USAGE_OPTION_REFUSED_HINT,
    call_failed,
    detect_stream_error,
    is_stream_error,
    reconstruct_from_sse,
    stream_finished,
)
from .tool_record import Recorder as ToolRecorder
from .tool_record import visible_search
from .universal import Universal
from .universal import events as managed_events

logger = logging.getLogger(__name__)


def _one_line(value: object) -> str:
    """A request-supplied value made safe for a log line: control
    characters could otherwise forge extra lines in the log."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value)[:200])
    return text.replace("\r", " ").replace("\n", " ")


# Built SPA assets (dashboard-app/ → vite build). Absent in source checkouts.
_SPA_DIR = Path(__file__).parent / "static"

_DEFAULT_LLM_PATHS = {"v1/chat/completions", "v1/completions", "v1/messages", "v1/responses"}
_extra = os.getenv("AGENTICLEDGER_EXTRA_PATHS", "")
_LLM_PATHS = _DEFAULT_LLM_PATHS | {p.strip().strip("/") for p in _extra.split(",") if p.strip().strip("/")}
# Free metering endpoints: captured for a complete record, but exempt from
# rate-limit/budget enforcement (the calls cost nothing) and never streamed.
_COUNT_TOKENS_PATHS = {"v1/messages/count_tokens"}
_CAPTURED_PATHS = _LLM_PATHS | _COUNT_TOKENS_PATHS
# The same calls under other spellings. Gateways serve a model call at more
# than one address: without the version prefix (LiteLLM's own guides use that
# one), under /openai or /anthropic, behind an account or gateway prefix
# (OpenRouter's api/v1/, Cloudflare's v1/<account>/<gateway>/openai/), as
# /engines/<model>/..., or with a trailing slash. Each of them reaches a
# model, so each is recorded and held to the same limits. "chat/completions"
# means one thing wherever it sits. The shorter names are also used for other
# things (a thread's messages), so they count only directly under v1/,
# openai/ or anthropic/, as /engines/<model>/..., or on their own.
_CALL_TAILS = ("messages/count_tokens", "chat/completions", "completions", "responses", "messages")
_CALL_HEADS = ("v1/", "openai/", "anthropic/")


def _head_ok(head: str) -> bool:
    return not head or any(head == h or head.endswith(f"/{h}") for h in _CALL_HEADS)


def _call_prefix_ok(prefix: str) -> bool:
    """What may stand before a call's last words: nothing, or anything
    ending in v1/, openai/ or anthropic/, then optionally engines/<model>/.
    Plain string checks: this runs on every address a client writes."""
    if _head_ok(prefix):
        return True
    at = prefix.find("engines/")
    while at != -1:
        if len(prefix) >= at + 10 and prefix.endswith("/") and _head_ok(prefix[:at]):
            return True
        at = prefix.find("engines/", at + 1)
    return False
# On their own these names are common outside model APIs too (/messages is
# also an MCP transport), so there the body has to name a model to count.
_BARE_TAILS = frozenset({"messages", "responses", "completions", "messages/count_tokens"})


def _call_path(path: str) -> str:
    """The path used to decide what kind of call this is. The request
    itself is still sent upstream on the path the client wrote."""
    plain = re.sub(r"/{2,}", "/", path).strip("/")
    if plain in _CAPTURED_PATHS or providers.captures(plain):
        return plain
    for tail in _CALL_TAILS:
        if plain == tail or plain.endswith(f"/{tail}"):
            prefix = plain[:len(plain) - len(tail)]
            if tail == "chat/completions" or _call_prefix_ok(prefix):
                return f"v1/{tail}"
            break
    return path


def _unsendable(path: str) -> bool:
    """A path that would not reach the upstream as it reads here. A `.` or
    `..` segment is resolved on the way out, so the call would be judged as
    one address and arrive at another. No model API uses them."""
    return any(segment in (".", "..") for segment in path.split("/"))

_AL_HEADERS = {
    "x-agenticledger-session-id",
    "x-agenticledger-user-id",
    "x-agenticledger-agent-name",
    "x-agenticledger-app-id",
    "x-agenticledger-parent-action-id",
    "x-agenticledger-environment",
    "x-agenticledger-handoff-from",
    "x-agenticledger-handoff-to",
    "x-agenticledger-framework",
    "x-agenticledger-run-id",
    "x-agenticledger-iteration",
    "x-agenticledger-ingest-key",
    "x-agenticledger-cache",
    APPROVAL_HEADER,
    "x-agenticledger-api-key",
    "x-agenticledger-token",
}


@dataclass
class _RunMeter:
    """One generation of cached spend, discarded on ceiling edits or repricing."""

    total: Optional[float] = None


@dataclass
class _CaptureJob:
    """The post-call work for one captured request — persisted inline (sync mode)
    or off the hot path by the background worker (async mode)."""
    action_id: str
    req: CanonicalRequest
    resp: CanonicalResponse
    status_code: int
    error_detail: Optional[str]
    meta: dict
    budget_warning: Optional[str]
    # #124: the admission reservation this call holds; released once its
    # real cost is recorded, or on drop. None when no wall applied.
    reservation: Optional[Reservation] = None
    completed: bool = False
    budget_estimate_usd: Optional[float] = None


def _extract_token(carrier) -> Optional[str]:
    """Pull an API token from a request/websocket: Bearer header, x-agenticledger-token, or ?token."""
    authz = carrier.headers.get("authorization") or ""
    if authz.lower().startswith("bearer "):
        return authz[7:].strip() or None
    return carrier.headers.get("x-agenticledger-token")


# Keys never ride in URLs (0.15): a query string lands in access logs,
# proxy logs, browser history and Referer headers. Credentials travel in
# headers; the one place a browser cannot set a header, the websocket
# handshake, uses a short-lived single-use ticket minted over a header.
_QUERY_KEY_PARAMS = ("api_key", "token")
# Headers a caller's own provider key travels in.
_CALLER_KEY_HEADERS = ("authorization", "x-api-key", "api-key", "x-goog-api-key")
_READY_TIMEOUT = 2.0
_WS_TICKET_TTL = 60.0
_WS_TICKET_MAX = 1000
_URL_KEY_REFUSED = (
    "Keys in the URL are not accepted (they end up in logs and browser "
    "history). Send the key in a header: x-agenticledger-api-key, "
    "Authorization: Bearer, or x-agenticledger-token.")


def _key_in_url(carrier) -> bool:
    return any(carrier.query_params.get(p) for p in _QUERY_KEY_PARAMS)


def _token_is_valid(row: dict) -> bool:
    """A token row is usable if it is not revoked, not expired, and has a known role."""
    if row.get("revoked_at") or row.get("person_removed_at"):
        return False
    expires_at = row.get("expires_at")
    if expires_at is not None and expires_at <= time.time():
        return False
    return valid_role(row.get("role", ""))


# Every way the wall says no, for /metrics: a fixed set so the counter
# stays low-cardinality and every reason exists at zero before it fires.
_REFUSAL_REASONS = (
    "calls_stopped", "provider_not_allowed", "model_not_allowed",
    "rate_limit_exceeded", "loop_detected", "run_stopped",
    "run_ceiling_reached", "budget_exceeded", "policy_denied", "approval_required",
    "approval_invalid", "budget_unavailable", "rate_unavailable",
)

_STOP_HINT = "lift it from the dashboard banner or DELETE /api/stop"


def _count_refusal(app: FastAPI, reason: str) -> None:
    """One more refusal at the wall, by reason. Never raises."""
    with suppress(Exception):
        app.state.refusals[reason] = app.state.refusals.get(reason, 0) + 1


def _stop_message(stop: Optional[dict]) -> str:
    who = (stop or {}).get("by") or "the operator"
    return f"all calls are stopped by {who} (stop all calls); {_STOP_HINT}"


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat()


def _operator_name(principal: Optional[Principal]) -> str:
    """The operator's name for a marker row and the banner: a token's
    name when it has one, else what kind of key was used."""
    if principal is None:
        return "the operator"
    if principal.name:
        return principal.name
    return {"master": "the admin key", "token": "a token"}.get(
        principal.source, "the operator")


def _reexec() -> None:
    """Keep shell overrides and refresh settings loaded from TOML."""
    from ..config import restart_environment

    os.execve(sys.executable, [sys.executable, "-m", "agenticledger.proxy"], restart_environment())


def _toml_loads(text: str) -> dict:
    if sys.version_info >= (3, 11):
        import tomllib
        return tomllib.loads(text)
    import tomli  # pragma: no cover - 3.10 only
    return tomli.loads(text)


def _record_capture_drop(app: FastAPI, action_id: Optional[str]) -> None:
    """A call was served to the agent but could not be recorded. Never re-raise —
    observability must not break the proxy — but make the loss visible."""
    with suppress(Exception):
        app.state.capture_dropped += 1
    logger.warning(
        "Capture failed for action_id=%s — call was served upstream but not recorded",
        action_id, exc_info=True,
    )


class _Broadcaster:
    """Fanout to all connected WebSocket clients."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    async def broadcast(self, data: dict) -> None:
        dead: set[WebSocket] = set()
        for client in tuple(self._clients):
            try:
                # Scoped browsers re-fetch through their normal project checks.
                # Never broadcast cross-project IDs, model names or tool metadata.
                refresh = client.state.scoped and data.get("type") != "calls_stopped"
                await client.send_json({"type": "refresh"} if refresh else data)
            except Exception:
                dead.add(client)
        self._clients -= dead


def upstream_timeouts(seconds: float) -> httpx.Timeout:
    """How long the ledger waits on a model server. The setting is the
    longest stretch with no data arriving: a call that keeps sending is
    never cut. Connecting keeps its own, shorter limit."""
    return httpx.Timeout(seconds, connect=min(seconds, 120.0))


def create_app(
    upstream_url: str,
    dsn: str,
    upstream_auto: bool = False,   # no upstream configured: route by wire format
    bedrock_gateway_url: Optional[str] = None,   # a company gateway that does Bedrock's auth itself
    listen_host: Optional[str] = None,   # the address the server is bound to, when the launcher knows it
    telemetry_calls: bool = False,   # record Claude Code's api_request telemetry as calls
    stream_usage=True,   # on | keep | off: ask for usage on streamed chat calls that do not say either way
    upstream_timeout: float = 600.0,   # seconds of silence from a model server before the ledger gives up
    budget_session: Optional[float] = None,
    budget_agent: Optional[float] = None,
    budget_daily: Optional[float] = None,
    budget_user: Optional[float] = None,   # max USD per user_id per UTC day
    budget_action: str = "block",   # "block" | "warn" | "both"
    budget_status: int = 429,       # 429 (default) or 402 — 402 stops client retry storms
    budget_unpriced: str = "allow",  # "allow": an unpriced model passes uncounted | "refuse"
    policy: Optional[Policy] = None,  # fleet-wide model and provider allow/deny lists
    alert_config: Optional[AlertConfig] = None,
    notify_config: Optional[NotifyConfig] = None,   # delivery: format, PagerDuty key, public URL
    rate_limit_config: Optional[RateLimitConfig] = None,
    async_capture: bool = False,
    capture_queue_max: int = 10_000,
    capture_level: str = "full",
    redactor: Optional[Redactor] = None,
    retention_days: Optional[float] = None,
    retention_interval_seconds: float = 3600.0,
    audit_enabled: bool = True,
    audit_strict: bool = False,   # refuse an audited action the log cannot record (503)
    audit_hmac_key: Optional[str] = None,   # keys the hash chain; plain sha256 otherwise
    audit_stdout: bool = False,   # one JSON line per audit row on stdout, for log scrapers
    loop_action: str = "warn",   # "warn" | "block" | "off"
    loop_max_steps: Optional[int] = None,
    loop_repeat_threshold: int = DEFAULT_REPEAT_THRESHOLD,
    loop_run_gap_seconds: float = DEFAULT_RUN_GAP_SECONDS,
    completion_promise: Optional[str] = None,
    digest_hour: Optional[int] = None,   # UTC hour (0-23) for the daily digest webhook
    replay_api_key: Optional[str] = None,   # enables POST /api/replay when set
    replay_targets: Optional[dict] = None,  # {"openai": {"url", "key"}, "anthropic": {...}}
    account_config: Optional[dict] = None,   # {"google": (client id, secret), "github": (...)}
    invites: Optional[bool] = None,   # may an administrator invite people; None: when no company sign-in exists
    oidc_config: Optional[OIDCConfig] = None,   # sign in with an identity provider (0.16)
    personal_keys: bool = False,   # may a signed-in person make keys for their own agents
    members_see_own: bool = False,   # everyone but administrators sees their own work and their projects
    gateway_config: Optional[dict | str] = None,
    managed_gateway: Optional[dict | str] = None,
    managed_transport=None,
    governance_config: Optional[dict | str] = None,
    agent_config: Optional[dict | str] = None,
    agent_source: Optional[Callable] = None,   # reads the agent settings again, for a change without a restart
    guardrail_config: Optional[dict | str] = None,
    billing_config: Optional[dict | str] = None,
    leader=None,
    relay_max_bytes: int = 32 * 1024 * 1024,
) -> FastAPI:

    broadcaster = _Broadcaster()
    _rate_limiter = RateLimiter(rate_limit_config or RateLimitConfig())
    # #124: in-flight reservations, so concurrent calls see each other at
    # every wall. Per process today; shared rows in the platform cycle.
    _reservations = ReservationLedger()
    if budget_action not in ("block", "both", "warn"):
        raise ValueError("Budget action must be block, both or warn.")
    if not 400 <= budget_status <= 599:
        raise ValueError("Budget refusal status must be an HTTP error.")
    for cap in (budget_daily, budget_agent, budget_session, budget_user):
        if cap is not None and (type(cap) not in (int, float) or not 0 <= cap < math.inf):
            raise ValueError("Budgets must be finite nonnegative numbers.")
    _budget_unpriced = budget_unpriced.strip().lower()
    if _budget_unpriced not in ("allow", "refuse"):
        raise ValueError("Budget unpriced policy must be allow or refuse.")
    _fleet_policy = policy or Policy()
    # Loop/run inference over the capture stream + optional in-path guard.
    _loop_action = loop_action if loop_action in ("warn", "block", "off") else "warn"
    _loop_tracker = LoopTracker(
        repeat_threshold=loop_repeat_threshold,
        run_gap_seconds=loop_run_gap_seconds,
        max_steps=loop_max_steps,
        completion_promise=completion_promise,
    )
    _attribution = AttributionResolver(_loop_tracker)
    # One door for every webhook (#123): retries, dedupe, history, native
    # payloads. The store is attached once the lifespan opens it.
    _notifier = Notifier(notify_config or NotifyConfig(
        webhook_url=(alert_config.webhook_url if alert_config else None)))
    _alert_config = alert_config or AlertConfig(
        webhook_url=None, cost_per_call=None,
        latency_ms=None, error_rate=None, daily_spend=None,
    )
    # When async_capture is on, post-call persistence runs on a background worker so
    # it never adds latency to the agent's call — at the cost of read-after-write
    # (a just-captured call may not be queryable for a brief moment). Default off.
    if async_capture and capture_queue_max <= 0:
        raise ValueError("Async capture requires a bounded queue.")
    _async_capture = async_capture
    _capture_queue: asyncio.Queue = asyncio.Queue(maxsize=capture_queue_max)
    # Data governance: capture level + optional redaction, applied to the stored copy
    # only (never to the response returned to the agent).
    _capture_level = normalize_capture_level(capture_level)
    _redactor = redactor
    gateway = Gateway(gateway_config, allow_cache=_capture_level == "full" and not (redactor and redactor.enabled))
    routing = GatewayAdmin(gateway, _fleet_policy)
    # Serialize the final replay source check + save with erasure. Never
    # hold the lock over an upstream request.
    _erasure_lock = asyncio.Lock()
    # Retention: when set, a background worker periodically deletes calls older than
    # this many days. None = keep forever.
    if retention_days is not None and not 0 <= retention_days < math.inf:
        raise ValueError("Retention must be a finite nonnegative number of days.")
    if not 0 < retention_interval_seconds < math.inf:
        raise ValueError("Retention interval must be finite and positive.")
    if type(relay_max_bytes) is not int or relay_max_bytes <= 0:
        raise ValueError("Relay byte limit must be positive.")
    upstream_timeout = parse_upstream_timeout(upstream_timeout)
    if upstream_timeout is None:
        raise ValueError("Upstream timeout must be a number of seconds from 1 to 86400.")
    _upstream_timeouts = upstream_timeouts(upstream_timeout)
    _retention_days = retention_days
    _retention_interval = retention_interval_seconds
    governance = Governance(governance_config, audit_enabled, budget_action)
    _audit_enabled = audit_enabled
    _audit_strict = bool(audit_strict)
    _audit_hmac_key = audit_hmac_key or None
    _audit_stdout = bool(audit_stdout)
    # Forwarding: a dedicated logger with a bare JSON formatter on stdout, so
    # a Kubernetes log pipeline or any SIEM agent scrapes the trail as-is.
    _audit_logger = logging.getLogger("agenticledger.audit")
    if _audit_stdout and not any(getattr(h, "_agenticledger_audit", False)
                                 for h in _audit_logger.handlers):
        _h = logging.StreamHandler(sys.stdout)
        _h.setFormatter(logging.Formatter("%(message)s"))
        _h._agenticledger_audit = True  # type: ignore[attr-defined]
        _audit_logger.addHandler(_h)
        _audit_logger.setLevel(logging.INFO)
        _audit_logger.propagate = False

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        store = await Store.connect(dsn, leader=leader) if leader else await Store.connect(dsn)
        app.state.store = store
        try:
            async with _running(app), universal.running(store, leader):
                yield
        finally:
            await store.close()

    @asynccontextmanager
    async def _running(app: FastAPI) -> AsyncIterator[None]:
        if leader:
            await _loop_tracker.recover(app.state.store)
        await routing.start(app.state.store)
        await platform.start(app.state.store)
        _notifier.store = app.state.store
        app.state.notifier = _notifier
        # Runs already summarized (before this boot) are not announced again.
        app.state.run_notified = set()
        with suppress(Exception):
            app.state.run_notified = await app.state.store.notified_targets(
                ("run_ended", "run_failed", "run_complete"))
        app.state.store.audit_hmac_key = _audit_hmac_key
        app.state.reservations = _reservations
        # Operator kill switch: run ids whose calls are refused at the wall.
        # Loaded once, kept in memory (the hot path must not pay a query),
        # persisted as marker rows so a restart keeps the wall up.
        app.state.stopped_runs = set(
            (await app.state.store.get_labels("stopped")).keys())
        # 0.11 spend meter: per-run cost ceilings ride the label rows, so
        # they survive restarts like the walls do. Spend counters seed
        # lazily from the store (once per ceiling change) and
        # tick in memory on every capture — the hot path pays no query.
        app.state.run_ceilings = {
            rid: lab["budget_usd"]
            for rid, lab in (await app.state.store.get_labels("run")).items()
            if lab.get("budget_usd")}
        app.state.run_spend = {}
        app.state.replay_jobs = {}
        app.state.replay_tasks = set()
        app.state.capture_tasks = set()
        app.state.dataset_reviews = bulk_replay.Reviews()
        app.state.dataset_slots = asyncio.Semaphore(4)
        app.state.stop_generation = 0
        # 0.15 stop all calls: the fleet-wide emergency stop rides a marker
        # row like the per-run kill switch, so a restart cannot lift it.
        _stop_marker = (await app.state.store.get_labels("fleet")).get("stop")
        app.state.calls_stopped = (
            {"by": _stop_marker.get("name"), "since": _stop_marker.get("updated_at")}
            if _stop_marker else None)
        app.state.ceiling_alerted = set()
        # Inferred-run identity survives restarts (#100): signatures still
        # inside the run gap are reloaded, so a loop's next iteration joins
        # the same tile and a stopped run's wall still matches it. Every
        # later change writes through, off the request's critical path.
        try:
            _loop_tracker.load_signatures(
                await app.state.store.get_run_signatures(
                    time.time() - loop_run_gap_seconds))
        except Exception:
            if leader:
                raise

        # Tracked so shutdown can flush stragglers before the store closes:
        # the wall must not lose its very last update to a restart.
        sig_tasks: set = set()
        app.state.sig_tasks = sig_tasks

        def _persist_sig(key: tuple, sig: dict) -> None:
            with suppress(Exception):
                task = asyncio.get_running_loop().create_task(
                    app.state.store.upsert_run_signature(
                        key[0], key[1], sig["run_id"],
                        sig.get("iteration"), sig["last_seen"]))
                sig_tasks.add(task)
                task.add_done_callback(sig_tasks.discard)

        _loop_tracker.set_persistence(_persist_sig)
        app.state.client = httpx.AsyncClient(
            base_url=upstream_url,
            timeout=_upstream_timeouts,
        )
        # Zero-config routing: with no explicit upstream, Anthropic-format
        # calls go to Anthropic while everything else keeps the OpenAI-format
        # default above. An explicitly configured upstream never creates this
        # client, so it always wins.
        app.state.client_anthropic = httpx.AsyncClient(
            base_url="https://api.anthropic.com",
            timeout=_upstream_timeouts,
        ) if upstream_auto else None
        # Direct Bedrock capture: the ledger signs with its own credentials,
        # read from the standard AWS chain. No signer, no Bedrock client;
        # the guard below then refuses Bedrock calls with the fix named.
        app.state.bedrock_signer = BedrockSigner.from_environment()
        app.state.client_bedrock = httpx.AsyncClient(
            base_url=app.state.bedrock_signer.endpoint, timeout=_upstream_timeouts,
        ) if app.state.bedrock_signer else None
        # Gateway mode: the company fronts Bedrock with a gateway that does
        # its own authentication (Claude Code's CLAUDE_CODE_SKIP_BEDROCK_AUTH
        # world). Bedrock-shaped calls go there exactly as the agent sent
        # them, headers included; the ledger signs nothing and needs no
        # AWS credentials. Found on user zero's company laptop.
        app.state.client_bedrock_gateway = httpx.AsyncClient(
            base_url=bedrock_gateway_url.rstrip("/"), timeout=_upstream_timeouts,
        ) if bedrock_gateway_url else None
        app.state.replay_clients = {
            prov: httpx.AsyncClient(base_url=cfg["url"], timeout=_upstream_timeouts)
            for prov, cfg in (replay_targets or {}).items()
        }
        app.state.leader = leader
        if leader:
            for client in (app.state.client, app.state.client_anthropic, app.state.client_bedrock,
                           app.state.client_bedrock_gateway, *app.state.replay_clients.values()):
                if client:
                    client.event_hooks["request"].append(leader.before_dispatch)
        app.state.broadcaster = broadcaster
        app.state.run_watch_once = _run_watch_once
        worker: Optional[asyncio.Task] = None
        if _async_capture:
            worker = asyncio.create_task(_capture_worker(app))
        retention_task: Optional[asyncio.Task] = None
        if _retention_days is not None:
            retention_task = asyncio.create_task(_retention_worker(app))
        digest_task: Optional[asyncio.Task] = None
        if digest_hour is not None and _alert_config.webhook_url:
            digest_task = asyncio.create_task(_digest_worker(app))
        watcher_task: Optional[asyncio.Task] = None
        if _notifier.enabled:
            watcher_task = asyncio.create_task(_run_watcher(app))
        try:
            yield
        finally:
            await _shutdown(app, worker, watcher_task, digest_task, retention_task, sig_tasks)

    async def _shutdown(app, worker, watcher_task, digest_task, retention_task, sig_tasks):
        # Tell tool servers their kept sessions are over, while the store can still take the audit rows.
        with suppress(Exception):
            await app.state.agents.close()
        if routing.pending:
            await asyncio.gather(*routing.pending.copy(), return_exceptions=True)
        # Finish disconnected and still-settling streams before draining the
        # queue. Only this app's tasks belong to this store and event loop.
        if app.state.capture_tasks:
            await asyncio.wait(app.state.capture_tasks.copy(), timeout=10)
            pending = tuple(app.state.capture_tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if watcher_task is not None:
            watcher_task.cancel()
            with suppress(asyncio.CancelledError):
                await watcher_task
        if digest_task is not None:
            digest_task.cancel()
            with suppress(asyncio.CancelledError):
                await digest_task
        if retention_task is not None:
            retention_task.cancel()
            with suppress(asyncio.CancelledError):
                await retention_task
        if worker is not None:
            # Flush pending captures, then stop the worker, before closing the store.
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(_capture_queue.join(), timeout=10.0)
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            while not _capture_queue.empty():
                job = _capture_queue.get_nowait()
                if isinstance(job, asyncio.Event):
                    job.set()
                else:
                    _record_capture_drop(app, job.action_id)
                    release_reservation(job.reservation)
                _capture_queue.task_done()
        if sig_tasks:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*sig_tasks, return_exceptions=True), timeout=5.0)
        pending_replays = list(app.state.replay_tasks)
        for task in pending_replays:
            task.cancel()
        if pending_replays:
            await asyncio.gather(*pending_replays, return_exceptions=True)
        # No remaining producer can start another notification.
        await _notifier.flush()
        gateway.clear()
        await governance.close()
        await app.state.client.aclose()
        if app.state.client_anthropic is not None:
            await app.state.client_anthropic.aclose()
        if getattr(app.state, "client_bedrock", None) is not None:
            await app.state.client_bedrock.aclose()
        if getattr(app.state, "client_bedrock_gateway", None) is not None:
            await app.state.client_bedrock_gateway.aclose()
        for rc in app.state.replay_clients.values():
            await rc.aclose()

    app = FastAPI(title="Agentic Ledger Proxy", lifespan=lifespan)
    # Count calls whose capture failed (served to the agent but not recorded), so
    # silent data loss is observable instead of invisible. Surfaced via /readyz.
    app.state.capture_dropped = 0
    app.state.capture_truncated = 0
    stream_usage = stream_usage_mode(stream_usage)
    app.state.stream_usage = stream_usage
    app.state.upstream_timeout = upstream_timeout
    app.state.capture_persisted = 0
    app.state.refusals = {}
    app.state.calls_stopped = None
    app.state.ws_tickets = {}
    app.state.audit_dropped = 0

    async def _run_spent(app_obj, run_id: str) -> Optional[float]:
        state = app_obj.state
        while run_id in state.run_ceilings:
            meter = state.run_spend.setdefault(run_id, _RunMeter())
            if meter.total is None:
                try:
                    total = await state.store.get_run_recent_cost(run_id, 0.0)
                except Exception:
                    logger.warning("Could not load run spend", exc_info=True)
                    return None
                if state.run_spend.get(run_id) is not meter:
                    continue  # a save or a ceiling edit invalidated this snapshot
                if meter.total is None:
                    meter.total = total
            return meter.total
        return 0.0

    # Serialize a session's checkpoint with captures and operator lifts.
    _session_locks = [asyncio.Lock() for _ in range(128)] if leader else []

    def _session_lock(session):
        return _session_locks[hash(session) % len(_session_locks)]

    async def _persist(job: _CaptureJob) -> None:
        if leader:
            async with _session_lock(job.meta.get("session_id")):
                await _persist_call(job)
        else:
            await _persist_call(job)

    async def _persist_call(job: _CaptureJob) -> None:
        """Do the post-call work for a captured request. The store write is the
        critical part (and counts the capture); span/broadcast/alerts are best-effort."""
        # Apply governance here so every sink (store, OTel span, dashboard) sees the
        # redacted/leveled copy. In async mode this runs off the request hot path.
        # Loop/run inference must run BEFORE the capture policy — metadata level
        # empties req.messages, and the chain hashes need the raw content.
        # count_tokens metering and framework utility calls (Claude Code's
        # small title/summary requests) carry conversation-shaped histories —
        # feeding them to the tracker would inflate step counts and reset
        # repeat streaks, so they stay out of inference.
        loop_fields = (
            _attribution.commit(job.action_id, job.req, job.resp, job.meta)
            if _loop_action != "off" and job.status_code == 200
            and job.resp.stop_reason != "count_tokens"
            and not is_utility_call(job.req, job.meta)
            else {}
        )
        if leader and loop_fields:
            loop_fields["checkpoint"] = _loop_tracker.checkpoint(job.meta.get("session_id"))
        if (platform.plan and job.status_code == 200 and job.completed
                and job.resp.stop_reason != "count_tokens"):
            loop_fields["billing"] = platform.meter(1)
        tool_executions = loop_fields.pop("tool_executions", [])
        # A call that succeeded with no usage reported has no cost to record.
        # Book an estimate from what was sent and what came back, so it still
        # counts toward the walls it passed. Sized before the capture policy
        # can drop the text.
        if (job.budget_estimate_usd is None and job.status_code == 200
                and job.resp.cost_usd is None and job.reservation is not None
                and job.reservation.amount > 0):
            job.budget_estimate_usd = estimate_missing_usage_cost(
                job.req, job.resp, job.reservation.amount)
        apply_capture_policy(job.req, job.resp, _capture_level, _redactor)
        job.error_detail = captured_error(job.error_detail, _capture_level, _redactor)
        # Tool arguments are prompt-shaped content and follow the same policy
        # (dropped at metadata level, redacted at full). Stored copy only.
        apply_tool_execution_policy(tool_executions, _capture_level, _redactor)
        store = app.state.store
        _tick_run = loop_fields.get("run_id") or job.meta.get("run_id")
        meter = app.state.run_spend.get(_tick_run)
        seeded = meter is not None and meter.total is not None
        await store.save(
            job.action_id, job.req, job.resp,
            status_code=job.status_code, error_detail=job.error_detail,
            budget_estimate_usd=job.budget_estimate_usd,
            **{**job.meta, **loop_fields},
        )
        if tool_executions:
            # Derived data — its failure must never count as a capture drop.
            with suppress(Exception):
                await store.save_tool_executions(tool_executions)
        app.state.capture_persisted += 1
        # Spend meter tick: keep the ceiling check query-free on the hot
        # path, and say something BEFORE the wall (80%), not only at it.
        if _tick_run and _tick_run in app.state.run_ceilings:
            if seeded and app.state.run_spend.get(_tick_run) is meter:
                meter.total += float(job.resp.cost_usd or job.budget_estimate_usd or 0)
                spent = meter.total
            else:
                # A seed racing the save may already include this call.
                app.state.run_spend.pop(_tick_run, None)
                spent = await _run_spent(app, _tick_run)
            ceiling = app.state.run_ceilings.get(_tick_run)
            if (ceiling and spent is not None and spent >= 0.8 * ceiling and _tick_run not in app.state.ceiling_alerted
                    and _notifier.enabled):
                app.state.ceiling_alerted.add(_tick_run)
                with suppress(Exception):
                    await _notifier.send({
                        "type": "run_ceiling_approaching",
                        "run_id": _tick_run,
                        "spent_usd": round(spent, 4),
                        "ceiling_usd": ceiling,
                        "message": (f"run '{_tick_run}' has spent ${spent:.2f} "
                                    f"of its ${ceiling:.2f} ceiling"
                                    + await _estimate_note(store, 0.0, "run", _tick_run, digits=2)),
                    }, key=f"run_ceiling_approaching:{_tick_run}", dedupe_seconds=86400)
        # The real cost is recorded and the run meter ticked: the estimate
        # has done its job. Releasing only now means no instant exists in
        # which a concurrent check under-counts this call.
        release_reservation(job.reservation)
        with suppress(Exception):
            emit_span(job.action_id, job.req, job.resp, status_code=job.status_code,
                      stream_error=is_stream_error(job.error_detail), **job.meta)
        with suppress(Exception):
            # Live Loop (#96): the event carries enough substance to stage
            # the call in the run detail the moment it happens — cost,
            # tokens, iteration, verdicts — instead of a page-level refetch.
            _detail = job.error_detail or ""
            await broadcaster.broadcast({
                "type": "call",
                "action_id": job.action_id,
                "session_id": job.meta.get("session_id"),
                "status_code": job.status_code,
                "budget_warning": bool(job.budget_warning),
                "run_id": loop_fields.get("run_id") or job.meta.get("run_id"),
                "iteration": loop_fields.get("iteration") or job.meta.get("iteration"),
                "model_id": job.req.model_id,
                "provider": job.req.provider,
                "cost_usd": job.resp.cost_usd,
                "budget_estimate_usd": job.budget_estimate_usd,
                "tokens_in": job.resp.tokens_in,
                "tokens_out": job.resp.tokens_out,
                "latency_ms": round(job.resp.latency_ms or 0, 1),
                "blocked": _detail.startswith("blocked:"),
                "error": call_failed(job.status_code, _detail),
                "flags": (json.loads(loop_fields["loop_flags"])
                          if loop_fields.get("loop_flags") else []),
            })
        with suppress(Exception):
            await check_and_fire(
                _alert_config, store, job.resp, job.action_id,
                job.meta.get("session_id"), job.meta.get("agent_name"), job.status_code,
                notifier=_notifier, error_detail=job.error_detail,
            )
        if loop_fields.get("loop_flags") and _notifier.enabled:
            with suppress(Exception):
                flags = json.loads(loop_fields["loop_flags"])
                _sid = job.meta.get("session_id")
                # A flagged loop keeps flagging on every step: say it once
                # per session and flag set every ten minutes.
                await _notifier.send({
                    "type": "loop_flag",
                    "message": f"Loop health flags raised: {loop_fields['loop_flags']}",
                    "flags": flags,
                    "action_id": job.action_id,
                    "session_id": _sid,
                    "run_id": loop_fields.get("run_id") or job.meta.get("run_id"),
                    "agent_name": job.meta.get("agent_name"),
                    "thread_id": loop_fields.get("thread_id"),
                    "step_index": loop_fields.get("step_index"),
                }, key=f"loop_flag:{_sid}:{','.join(sorted(flags))}", dedupe_seconds=600)
                # The morning report: the completion promise ends a run, so
                # send the whole run's story in one notification.
                run_id = loop_fields.get("run_id")
                if "completion_promise" in flags and run_id:
                    run = await store.get_run(run_id)
                    if run is not None:
                        app.state.run_notified.add(run_id)
                        await _notifier.send(
                            _run_summary("run_complete", run_id, run, "complete"),
                            key=f"run_complete:{run_id}", dedupe_seconds=86400)

    async def _capture_worker(app: FastAPI) -> None:
        """Drain the capture queue, persisting each job off the request hot path."""
        while True:
            job = await _capture_queue.get()
            if isinstance(job, asyncio.Event):
                job.set()
                _capture_queue.task_done()
                continue
            try:
                await _persist(job)
            except asyncio.CancelledError:
                _record_capture_drop(app, job.action_id)
                raise
            except Exception:
                _record_capture_drop(app, job.action_id)
            finally:
                # A dropped capture still spent real money, but the record
                # is gone; holding its estimate forever would starve the
                # wall. Idempotent after a normal persist.
                release_reservation(job.reservation)
                _capture_queue.task_done()

    async def _flush_prior_captures() -> None:
        # Wait only for captures already accepted when deletion starts.
        # Joining the entire queue could starve while agents keep writing.
        if app.state.capture_tasks:
            await asyncio.shield(asyncio.gather(*app.state.capture_tasks.copy()))
        if _async_capture:
            barrier = asyncio.Event()
            await _capture_queue.put(barrier)
            await barrier.wait()

    async def _retention_worker(app: FastAPI) -> None:
        """Periodically delete captured calls older than the retention window."""
        while True:
            try:
                cutoff = time.time() - _retention_days * 86400
                async with _erasure_lock:
                    deleted = await app.state.store.purge_older_than(cutoff)
                if deleted:
                    gateway.clear()
                    logger.info(
                        "Retention: purged %d calls older than %s days", deleted, _retention_days
                    )
            except Exception:
                logger.warning("Retention purge failed", exc_info=True)
            await asyncio.sleep(_retention_interval)

    async def _digest_worker(app: FastAPI) -> None:
        """Once a day at digest_hour UTC, post a spend digest for the last
        24h to the alert webhook (Slack-incoming-webhook friendly `text`)."""
        import datetime as _dt

        while True:
            now = _dt.datetime.now(_dt.timezone.utc)
            target = now.replace(hour=digest_hour, minute=0, second=0, microsecond=0)
            if target <= now:
                target += _dt.timedelta(days=1)
            await asyncio.sleep((target - now).total_seconds())
            try:
                raw = await app.state.store.get_report_aggregates(time.time() - 86400)
                report = build_report(raw["daily"], raw["models"], raw["agents"], days=1)
                await _notifier.send({
                    "type": "daily_digest",
                    "text": digest_text(report, hours=24),
                    "totals": report["totals"],
                })
            except Exception:
                logger.warning("Daily digest failed", exc_info=True)

    def _run_summary(kind: str, run_id: str, run: dict, how: str) -> dict:
        """One run's story in one notification: how it ended, what it did,
        what it cost. The same shape for complete, ended and failed."""
        missing = run.get("unpriced_calls") or 0
        cost = f"${(run.get('total_cost_usd') or 0):.2f}"
        if run.get("estimated_cost_usd"):
            cost += f" (includes estimate ${run['estimated_cost_usd']:.2f})"
        if missing:
            cost = ("unpriced" if missing == run["call_count"]
                    else f"{cost} plus {missing} unpriced calls")
        return {
            "type": kind, "unpriced_calls": missing,
            "message": (
                f"Run {run_id} {how}: "
                f"{run.get('iterations') or '?'} iterations, "
                f"{run['call_count']} calls, "
                f"{cost}, "
                f"{run.get('flagged_calls') or 0} flagged calls."
            ),
            "run_id": run_id,
            "iterations": run.get("iterations"),
            "call_count": run["call_count"],
            "session_count": run.get("session_count"),
            "total_cost_usd": run.get("total_cost_usd"),
            "total_tokens_in": run.get("total_tokens_in"),
            "total_tokens_out": run.get("total_tokens_out"),
            "flagged_calls": run.get("flagged_calls"),
            "started_at": run.get("started_at"),
            "last_call_at": run.get("last_call_at"),
        }

    async def _run_watch_once(app: FastAPI) -> list[str]:
        """One pass of the end-of-run watcher: every run whose status has
        become ended since the last pass gets its summary, as run_failed
        when its last iteration ended in an error, else run_ended. Runs
        that ended before this process was watching (older than twice the
        run gap) are marked seen without a notification, so a boot never
        re-announces history. Returns the run ids announced."""
        store = app.state.store
        announced: list[str] = []
        runs = await store.list_runs(limit=200)
        ended = await store.get_run_end_markers([r["run_id"] for r in runs])
        now = time.time()
        for r in runs:
            run_id = r["run_id"]
            if run_id in app.state.run_notified:
                continue
            row = _with_run_status(dict(r), loop_run_gap_seconds,
                                   explicitly_ended=_end_marker_holds(r, ended.get(run_id)),
                                   stopped=run_id in app.state.stopped_runs)
            if row["status"] != "ended":
                continue
            app.state.run_notified.add(run_id)
            try:
                last = datetime.datetime.fromisoformat(str(r.get("last_call_at")))
                age = now - last.timestamp()
            except Exception:
                age = 0.0
            if age > 2 * loop_run_gap_seconds:
                continue
            failed = False
            with suppress(Exception):
                iterations = await store.get_run_iterations(run_id)
                failed = bool(iterations and (iterations[-1].get("error_calls") or 0))
            kind = "run_failed" if failed else "run_ended"
            how = ("ended with its last iteration failing" if failed
                   else "ended (no calls for a while)")
            await _notifier.send(_run_summary(kind, run_id, r, how),
                                 key=f"{kind}:{run_id}", dedupe_seconds=86400)
            announced.append(run_id)
        return announced

    async def _run_watcher(app: FastAPI) -> None:
        """Every minute, announce runs that went quiet. Never dies on an
        error: the next pass tries again."""
        while True:
            await asyncio.sleep(60)
            try:
                await _run_watch_once(app)
            except Exception:
                logger.warning("Run watcher pass failed", exc_info=True)

    def _notify_blocked(error_type: str, reason: str, run_id: Optional[str],
                        session_id: Optional[str]) -> None:
        """A run stopped at the wall is the overnight event the operator
        most wants to hear about: one notification per run and reason per
        hour, never on the request path. Rate-limit and loop refusals are
        the wall doing routine work and stay in the ledger only."""
        if error_type in ("rate_limit_exceeded", "loop_detected") or not _notifier.enabled:
            return
        target = run_id or session_id
        if not target:
            return
        with suppress(Exception):
            asyncio.get_running_loop().create_task(_notifier.send({
                "type": "run_blocked",
                "reason": error_type,
                "message": reason,
                "run_id": run_id,
                "session_id": session_id,
            }, key=f"run_blocked:{target}:{error_type}", dedupe_seconds=3600))

    async def _capture(job: _CaptureJob) -> None:
        """Persist a captured call — enqueued (async mode) or inline (sync mode)."""
        if _async_capture:
            try:
                _capture_queue.put_nowait(job)
            except asyncio.QueueFull:
                # Shed load rather than block the agent's response; the drop is counted.
                _record_capture_drop(app, job.action_id)
                release_reservation(job.reservation)
        else:
            try:
                await _persist(job)
            except asyncio.CancelledError:
                _record_capture_drop(app, job.action_id)
                raise
            except Exception:
                _record_capture_drop(app, job.action_id)
            finally:
                release_reservation(job.reservation)

    _api_key = secret_env("AGENTICLEDGER_API_KEY")
    # Optional proxy-ingest key. When set, the proxy refuses to forward a request
    # unless it carries a matching x-agenticledger-ingest-key — closing the open relay.
    # When unset the proxy forwards anything (zero-config dev UX); __main__ warns loudly.
    _ingest_key = secret_env("AGENTICLEDGER_INGEST_KEY")
    if _api_key and _api_key == _ingest_key:
        raise ValueError("Use distinct dashboard and ingest keys.")
    if leader and (not _api_key or not _ingest_key or len({_api_key, _ingest_key, _audit_hmac_key}) != 3):
        raise ValueError("Missing or duplicate tenant credentials during promotion.")
    # Read/management endpoints enforce auth only when a master key is configured.
    # The master key grants admin (and is the bootstrap for minting tokens); API
    # tokens grant their own role. When unset, access is open (dev UX) and __main__ warns.
    # 0.16 identity: with an identity provider configured, a browser signs
    # in and holds a cookie that points at a server-side sign-in row;
    # keys keep working for scripts and agents. Either one turns the gate on.
    _oidc = OIDCClient(oidc_config) if oidc_config and oidc_config.enabled else None
    if _oidc is not None:
        for problem in oidc_config.problems():
            logger.warning("Sign-in: %s", problem)
    _signin_rules = oidc_config or OIDCConfig()      # how long a sign-in lasts, whoever vouched for it
    _ways = joining.accounts(account_config or {})
    # A company sign-in service decides by itself who comes in, unless told that invites may too.
    _invites = invites if invites is not None else bool(_ways or (_api_key and _oidc is None))
    if (_ways or invites) and not _api_key and _oidc is None:
        raise ValueError("Set AGENTICLEDGER_API_KEY too. It is what the first administrator uses to invite people.")
    _people_sign_in = bool(_oidc is not None or _ways or _invites)
    _auth_enabled = bool(_api_key) or _oidc is not None
    app.state.oidc, app.state.ways = _oidc, _ways   # tests route them at in-process providers
    _SIGNIN_COOKIE = "agenticledger_signin"
    _auth_states: dict[str, dict] = {}     # state -> {verifier, nonce, created, next}
    _signin_cache: dict[str, tuple[dict, float]] = {}   # signin id -> (row, cached at)
    # The remote guard: with no configured key, LOOPBACK callers keep the
    # zero-config open dashboard, but a caller from any other machine must
    # present the auto-generated pairing key (`agenticledger remote` prints the
    # pairing link). This applies even behind tunnels and on explicit LAN binds.
    _pairing_key = None if _auth_enabled else load_or_create_pairing_key(
        Path.home() / ".agenticledger" / "pairing.key")
    # Bound to loopback: no other device can connect, so no same-network
    # link is ever handed out (it would be a dead link).
    _local_only = bool(listen_host) and bind_is_local(listen_host)

    def _effective_client_host(carrier) -> Optional[str]:
        """Forwarding metadata may narrow local trust, never grant it."""
        client = getattr(carrier, "client", None)
        peer = client.host if client else None
        if not client_is_local(peer):
            return peer
        if "forwarded" in carrier.headers:
            return "unknown"   # only a proxy adds it; the real caller is elsewhere
        for field in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip"):
            for value in carrier.headers.getlist(field):
                for hop in value.split(","):
                    address = hop.strip()
                    if not address:
                        return "unknown"
                    if not client_is_local(address):
                        return address
        return peer

    def _trusted_local(carrier) -> bool:
        """The one definition of a trusted local caller, used wherever the
        ledger gives something without a key (the open dashboard, its live
        socket, pairing info) or lends a credential it holds (Bedrock
        signing). All three must hold:

        * the connection comes from this machine (loopback peer);
        * no forwarding header says the real caller is somewhere else;
        * the Host header names this machine by a loopback name.

        The third closes DNS rebinding (a web page whose name is pointed at
        127.0.0.1 after it loads) and a reverse proxy on this machine that
        passes the visitor's Host through. Both arrive from loopback under a
        name that is not this machine's, and both need a key like any
        remote caller. curl, SDKs, hooks and MCP clients pointed at
        localhost or 127.0.0.1 send a loopback Host and are unaffected.

        Known limit: a proxy on this machine that adds no forwarding header
        and hands over a loopback Host (it rewrites Host, or the visitor
        sent "Host: localhost") cannot be told from a local program. Only a
        forwarding header from the proxy or a configured API key closes
        that; docs/deployment.md says so."""
        peer = _effective_client_host(carrier)
        if not peer or not client_is_local(peer):
            return False
        hosts = carrier.headers.getlist("host")
        return (len(hosts) == 1
                and all(host_names_this_machine(h)
                        for h in hosts + carrier.headers.getlist("x-forwarded-host")))

    _ws_refusals_logged: set = set()

    def _own_sites(carrier) -> set:
        """Every address a browser can have loaded this ledger's pages
        from, derived the way sign-in derives its public address: the
        configured public URL, what a proxy in front forwards
        (X-Forwarded-Proto and X-Forwarded-Host), and the request itself."""
        headers = carrier.headers
        scheme = {"ws": "http", "wss": "https"}.get(carrier.url.scheme, carrier.url.scheme)
        proto = (headers.get("x-forwarded-proto") or scheme).split(",")[0].strip().lower()
        sites = {site_key(f"{proto}://{host.split(',')[0].strip()}")
                 for host in (headers.get("x-forwarded-host"), headers.get("host")) if host}
        for public in (oidc_config and oidc_config.public_url,
                       notify_config and notify_config.public_url):
            if public:
                sites.add(site_key(public))
        sites.discard(None)
        return sites

    def _same_site_browser(carrier) -> bool:
        return browser_origin_allowed(carrier.headers, _own_sites(carrier))

    def _open_access_allowed(carrier) -> bool:
        """May this credential-less carrier use the open (no-key) dashboard?

        A browser page from another site is refused outright. A trusted
        local caller is let in. Everyone else, which includes visitors that
        cloudflared, tailscale serve or nginx deliver FROM loopback, must
        present the pairing key.
        """
        if not _same_site_browser(carrier):
            raise HTTPException(
                403, "Refused: this request came from a web page on another site. "
                     "If the dashboard sits behind a reverse proxy, the proxy must "
                     "pass the Host header through unchanged, port included "
                     "(nginx: $http_host, not $host).")
        if _trusted_local(carrier):
            return True
        if _pairing_key is None:
            return False
        candidates = (
            carrier.headers.get("x-agenticledger-api-key"),
            _extract_token(carrier),
        )
        return any(c and secrets.compare_digest(c, _pairing_key) for c in candidates)

    def _forged_browser_write(request: Request, own_key: bool = False) -> bool:
        """True when a web page other than the ledger's own is trying to
        write a record without a key. Clients that are not browsers send no
        browser headers and are never refused here.

        Two kinds of page are refused. A page on another site: a browser
        lets it send only a bare request, so one that carries the caller's
        own provider key (``own_key``) is a desktop app with a page-like
        Origin, not a hostile page, and passes. And a rebinding page, which
        looks same-site but reaches the ledger straight over loopback under
        a name that is not this machine's."""
        if not from_browser(request.headers):
            return False
        if not _same_site_browser(request):
            # A web page's Origin is http(s), or "null" when sandboxed, and
            # a page cannot choose it. An extension or a desktop webview
            # (chrome-extension://, vscode-webview://, tauri://) is a
            # program the user installed, and a keyless local model gives
            # it no key to send.
            origins = request.headers.getlist("origin")
            app_like = bool(origins) and all(
                "://" in o and o.split("://", 1)[0].lower() not in ("http", "https") for o in origins)
            return not (own_key or app_like)
        peer = _effective_client_host(request)
        return bool(peer) and client_is_local(peer) and not _trusted_local(request)

    _FORGED_WRITE = {"error": {
        "type": "permission_error",
        "message": "Refused: a web page on another site cannot write to this ledger."}}

    def _public_base(request) -> str:
        """Where a browser reaches this ledger: the operator's public URL,
        else what the request itself says (forwarded headers honoured)."""
        if oidc_config and oidc_config.public_url:
            return oidc_config.public_url.rstrip("/")
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") \
            or request.url.netloc
        return f"{proto}://{host}"

    async def _signin_principal(carrier) -> Optional[Principal]:
        """The person behind the sign-in cookie, if the sign-in is alive:
        not revoked, inside its absolute lifetime, and used within the idle
        window. Looked up once a minute per sign-in, not per request."""
        if not _people_sign_in:
            return None
        signin_id = carrier.cookies.get(_SIGNIN_COOKIE)
        if not signin_id:
            return None
        now = time.time()
        cached = _signin_cache.get(signin_id)
        row = cached[0] if cached and now - cached[1] < 60 else None
        if row is None:
            row = await carrier.app.state.store.get_signin(signin_id)
            if row is None:
                _signin_cache.pop(signin_id, None)
                return None
            _signin_cache[signin_id] = (row, now)
        if now >= row["expires_at"] or now - row["last_seen_at"] > joining.lasts(row, _signin_rules)[0]:
            _signin_cache.pop(signin_id, None)
            with suppress(Exception):
                await carrier.app.state.store.revoke_signin(signin_id, now)
            return None
        if now - row["last_seen_at"] > 60:
            row["last_seen_at"] = now
            with suppress(Exception):
                await carrier.app.state.store.touch_signin(signin_id, now)
        return Principal(row["role"], "sso", None, row.get("email") or row.get("name"),
                         person_id=row["person_id"], signin_id=signin_id,
                         projects=people.sees(row, members_see_own))

    def _same_origin(request: Request) -> bool:
        """A cookie is an ambient credential, so a mutating request must
        come from this dashboard's own origin. Browsers say so on every
        same-origin fetch; a request that says nothing is refused."""
        site = request.headers.get("sec-fetch-site")
        if site in ("same-origin", "none"):
            return True
        source = request.headers.get("origin") or request.headers.get("referer")
        if not source:
            return False
        source_host = source.split("//", 1)[-1].split("/", 1)[0].lower()
        own = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").lower()
        public = _public_base(request).split("//", 1)[-1].lower()
        return source_host in (own, public)

    async def _authenticate(carrier) -> Optional[Principal]:
        """Resolve a Principal from a request/websocket, or None if no valid credential.

        Every header channel (x-agenticledger-api-key, Authorization: Bearer,
        x-agenticledger-token) accepts every kind of key; the server sorts
        out what it was handed. Asymmetry here caused real bugs: minted
        tokens pasted into the dashboard's ⚿ field silently 401'd. Query
        strings are not a channel: see _URL_KEY_REFUSED."""
        signed_in = await _signin_principal(carrier)
        if signed_in is not None:
            return signed_in
        candidates = [c for c in (
            carrier.headers.get("x-agenticledger-api-key"),
            _extract_token(carrier),
        ) if c]
        for cand in candidates:
            if _api_key and hmac.compare_digest(cand, _api_key):
                return Principal(ROLE_ADMIN, "master")
        for cand in candidates:
            row = await carrier.app.state.store.get_token_by_hash(hash_token(cand))
            if row and _token_is_valid(row):
                return Principal(row["role"], "token", row.get("token_id"), row.get("name"))
        return None

    async def _require(request: Request, role: str) -> Principal:
        """Enforce that the request carries a credential satisfying ``role``.
        A refusal is itself an audit event: failed logins and forbidden
        attempts are what a security team looks for first."""
        if not _auth_enabled:
            if _open_access_allowed(request):
                return Principal(ROLE_ADMIN, "open")
            await _audit(None, request, "auth_failed", request.url.path,
                         "401: remote access without the pairing key",
                         actor_source="rejected")
            raise HTTPException(
                status_code=401,
                detail=_URL_KEY_REFUSED if _key_in_url(request) else
                       "Remote access needs the key. On the machine running the "
                       "ledger: agenticledger share prints the pairing link.")
        principal = await _authenticate(request)
        if principal is None:
            await _audit(None, request, "auth_failed", request.url.path,
                         "401: no valid credential", actor_source="rejected")
            raise HTTPException(
                status_code=401,
                detail=_URL_KEY_REFUSED if _key_in_url(request) else "Unauthorized")
        if not role_satisfies(principal.role, role):
            await _audit(principal, request, "auth_failed", request.url.path,
                         f"403: requires '{role}' role")
            raise HTTPException(status_code=403, detail=f"Forbidden: requires '{role}' role")
        if (principal.source == "sso" and request.method not in ("GET", "HEAD", "OPTIONS")
                and not _same_origin(request)):
            await _audit(principal, request, "csrf_refused", request.url.path,
                         "403: cross-site request with a sign-in cookie")
            raise HTTPException(status_code=403,
                                detail="Refused: this request did not come from the "
                                       "dashboard's own origin.")
        return principal

    async def _require_fleet(request: Request, role: str) -> Principal:
        principal = await _require(request, role)
        if principal.projects is not None:
            raise HTTPException(403, "This operation requires fleet access.")
        return principal

    async def _audit(
        principal: Optional[Principal], request: Request,
        action: str, target: Optional[str] = None, details: Optional[str] = None,
        actor_source: Optional[str] = None, *, change=None, required=False,
    ) -> None:
        """Record a sensitive access or mutation as a chained audit row.

        Fail-open by default: a write that fails is counted, logged loudly,
        and the request proceeds (an audit-store hiccup must not take a
        laptop's dashboard down). With AGENTICLEDGER_AUDIT_STRICT on, an
        action the log cannot record is refused with 503, so a callsite
        must audit BEFORE the effect it records. Each stored row is then
        forwarded (stdout JSON lines, OTLP logs) as the external anchor.
        """
        if not _audit_enabled:
            if change or required:
                raise HTTPException(503, "This action requires audit logging.")
            return
        entry = {
            "id": str(uuid.uuid4()),
            "timestamp": time.time(),
            "actor_role": principal.role if principal else None,
            "actor_source": actor_source or (principal.source if principal else "open"),
            "actor": (getattr(principal, "entity", "") or principal.name or principal.token_id) if principal else None,
            "action": action,
            "target": target,
            "details": details,
            "client": _effective_client_host(request),
        }
        try:
            if change:
                stored = await app.state.store.add_audit(entry, change=change)
            else:
                stored = await app.state.store.add_audit(entry)
        except ApprovalConflict:
            if action == "gateway_publish":
                raise HTTPException(409, "Routing changed. Reload the gateway before publishing.") from None
            raise HTTPException(409, "Approval unavailable or already decided.") from None
        except Exception:
            app.state.audit_dropped += 1
            logger.warning("Audit write failed for %s %s",
                           _one_line(action), _one_line(target), exc_info=True)
            if _audit_strict or change or required:
                raise HTTPException(
                    status_code=503,
                    detail=("Routing could not be saved and audited." if action == "gateway_publish" else
                            "The approval could not be audited. No change was made." if change else
                            "The audit log is unavailable. This action was refused." if required else
                            "The audit log is unavailable and AGENTICLEDGER_AUDIT_STRICT "
                            "is on, so this action was refused.")) from None
            return
        if _audit_stdout:
            with suppress(Exception):
                _audit_logger.info(json.dumps(stored, default=str, separators=(",", ":")))
        with suppress(Exception):
            emit_audit_log(stored)

    # ── Health ───────────────────────────────────────────────────────────────

    @app.get("/health")
    async def health() -> JSONResponse:
        """Liveness — the process is up. Always 200; does not touch the store."""
        try:
            from importlib.metadata import version as _v
            _version = _v("agentic-ledger")
        except Exception:
            _version = "unknown"
        # The Bedrock signing truth, reason included — which shell started
        # the service (and with what credentials) is otherwise invisible,
        # and that invisibility cost an hour of digging on a real machine.
        signer = getattr(app.state, "bedrock_signer", None)
        gateway = getattr(app.state, "client_bedrock_gateway", None)
        if gateway is not None:
            bedrock = f"forwarding as sent to the gateway at {gateway.base_url}"
        elif signer is not None:
            bedrock = f"signing as the ledger in {signer.region}"
        elif BedrockSigner.last_failure:
            bedrock = f"off — {BedrockSigner.last_failure}"
        else:
            bedrock = "off — no AWS credentials in the service's environment"
        return JSONResponse({"status": "ok", "version": _version, "bedrock": bedrock,
                             **({"local_only": _local_only} if listen_host else {}),
                             **({"role": "active"} if leader else {}),
                             **({"demo_dataset": app.state.demo_dataset}
                                if getattr(app.state, "demo_dataset", None) else {}),
                             "instance": os.environ.get("AGENTICLEDGER_INSTANCE") or None,
                             "calls_stopped": bool(getattr(app.state, "calls_stopped", None))})

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        """Readiness — the store is reachable. 503 when it isn't, so load balancers
        and k8s can stop routing traffic. Also surfaces the dropped-capture count."""
        store = getattr(app.state, "store", None)
        db_ok = False
        if store is not None:
            try:
                await asyncio.wait_for(store.ping(), timeout=_READY_TIMEOUT)
                db_ok = True
            except Exception:
                logger.warning("Readiness check: store ping failed", exc_info=True)
        body = {
            "status": "ok" if db_ok else "unavailable",
            "store": "ok" if db_ok else "error",
            "capture_dropped": getattr(app.state, "capture_dropped", 0),
            "capture_truncated": app.state.capture_truncated,
            "gateway_record_failures": getattr(app.state, "gateway_record_failures", 0),
        }
        return JSONResponse(body, status_code=200 if db_ok else 503)

    @app.get("/metrics")
    async def metrics() -> Response:
        """Prometheus text-format metrics (low-cardinality; no per-session labels)."""
        persisted = getattr(app.state, "capture_persisted", 0)
        dropped = getattr(app.state, "capture_dropped", 0)
        depth = _capture_queue.qsize() if _async_capture else 0
        lines = [
            "# HELP agenticledger_captures_persisted_total Calls successfully recorded to the store.",
            "# TYPE agenticledger_captures_persisted_total counter",
            f"agenticledger_captures_persisted_total {persisted}",
            "# HELP agenticledger_captures_dropped_total Calls served but not recorded (error or queue overflow).",
            "# TYPE agenticledger_captures_dropped_total counter",
            f"agenticledger_captures_dropped_total {dropped}",
            "# HELP agenticledger_gateway_record_failures_total Tool gateway calls whose record could not be written or closed.",
            "# TYPE agenticledger_gateway_record_failures_total counter",
            f"agenticledger_gateway_record_failures_total {getattr(app.state, 'gateway_record_failures', 0)}",
            "# HELP agenticledger_capture_truncated_total Streams exceeding the relay capture limit.",
            "# TYPE agenticledger_capture_truncated_total counter",
            f"agenticledger_capture_truncated_total {app.state.capture_truncated}",
            "# HELP agenticledger_capture_queue_depth Capture jobs awaiting persistence (async mode).",
            "# TYPE agenticledger_capture_queue_depth gauge",
            f"agenticledger_capture_queue_depth {depth}",
            "# HELP agenticledger_capture_async Whether async capture is enabled (1) or not (0).",
            "# TYPE agenticledger_capture_async gauge",
            f"agenticledger_capture_async {1 if _async_capture else 0}",
            "# HELP agenticledger_audit_dropped_total Audit rows that could not be written.",
            "# TYPE agenticledger_audit_dropped_total counter",
            f"agenticledger_audit_dropped_total {getattr(app.state, 'audit_dropped', 0)}",
            "# HELP agenticledger_audit_strict Whether an unrecordable action is refused (1) or allowed (0).",
            "# TYPE agenticledger_audit_strict gauge",
            f"agenticledger_audit_strict {1 if _audit_strict else 0}",
            "# HELP agenticledger_calls_stopped Whether stop all calls is engaged (1) or not (0).",
            "# TYPE agenticledger_calls_stopped gauge",
            f"agenticledger_calls_stopped {1 if getattr(app.state, 'calls_stopped', None) else 0}",
            "# HELP agenticledger_refusals_total Calls refused at the wall, by reason.",
            "# TYPE agenticledger_refusals_total counter",
        ]
        lines += [
            "# HELP agenticledger_notifications_total Notifications by outcome.",
            "# TYPE agenticledger_notifications_total counter",
            f'agenticledger_notifications_total{{outcome="delivered"}} {_notifier.delivered}',
            f'agenticledger_notifications_total{{outcome="failed"}} {_notifier.failed}',
            f'agenticledger_notifications_total{{outcome="suppressed"}} {_notifier.suppressed}',
        ]
        lines.extend(gateway.metrics())
        refusals = getattr(app.state, "refusals", {})
        lines += [f'agenticledger_refusals_total{{reason="{r}"}} {refusals.get(r, 0)}'
                  for r in _REFUSAL_REASONS]
        return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")

    # ── Dashboard ────────────────────────────────────────────────────────────

    # Dashboard HTML shells are served without auth — they carry no ledger
    # data (every number comes from the individually-gated /api endpoints),
    # and the ⚿ key panel lives inside the page, so gating the shell would
    # lock the door with the keyhole behind it (the login-page pattern).

    _SPA_PAGE_HEADERS = {"Cache-Control": "no-cache"}
    _HASHED_ASSET = re.compile(r"-[A-Za-z0-9_-]{8,}\.(?:js|css)$")

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request) -> HTMLResponse:
        """The web app (React SPA). Wheel and Docker installs always ship the
        build; a source checkout without one gets told how to make it."""
        index = _SPA_DIR / "index.html"
        if index.is_file():
            return HTMLResponse(index.read_text(encoding="utf-8"), headers=_SPA_PAGE_HEADERS)
        raise HTTPException(
            status_code=404,
            detail="Web app not built — run `npm run build` in dashboard-app/ "
                   "(PyPI and Docker installs include it).",
        )

    # ── Web app (React SPA — Loop Lens) ──────────────────────────────────────
    # Built from dashboard-app/ into agenticledger/proxy/static/ and shipped in
    # the wheel. When the assets are missing (e.g. a source checkout without a
    # Node build), / and /app explain how to build them.

    @app.get("/app", response_class=HTMLResponse)
    async def spa_index(request: Request) -> HTMLResponse:
        index = _SPA_DIR / "index.html"
        if not index.is_file():
            raise HTTPException(
                status_code=404,
                detail="Web app not built — run `npm run build` in dashboard-app/ "
                       "(PyPI and Docker installs include it).",
            )
        return HTMLResponse(index.read_text(encoding="utf-8"), headers=_SPA_PAGE_HEADERS)

    @app.get("/app/assets/{filename}")
    async def spa_asset(filename: str) -> FileResponse:
        # Hashed build artifacts (js/css) — no data inside, served ungated so
        # the browser can load them without credential plumbing. Serve by
        # exact match against the directory listing: the request name is only
        # ever used as a lookup key, and the path handed to FileResponse
        # comes from our own scandir — user input never becomes a path.
        try:
            entries = {e.name: e.path for e in os.scandir(_SPA_DIR / "assets") if e.is_file()}
        except OSError:
            raise HTTPException(status_code=404) from None
        path = entries.get(filename)
        if path is None:
            raise HTTPException(status_code=404)
        # A content-hashed name (index-D_xj1JQl.js) never changes meaning,
        # so it can be cached for good; the unhashed images cannot.
        hashed = bool(_HASHED_ASSET.search(filename))
        return FileResponse(path, headers={
            "Cache-Control": "public, max-age=31536000, immutable" if hashed else "no-cache",
        })

    # ── WebSocket (live events) ───────────────────────────────────────────────

    def _redeem_ws_ticket(ticket: Optional[str]) -> tuple[bool, Optional[Principal]]:
        """One ticket, one handshake, within its minute. Returns (valid,
        principal); the principal is None for an open instance."""
        tickets: dict = app.state.ws_tickets
        now = time.time()
        for stale in [t for t, (_, exp) in tickets.items() if exp <= now]:
            tickets.pop(stale, None)
        if not ticket:
            return False, None
        entry = tickets.pop(ticket, None)
        if entry is None:
            return False, None
        principal, _exp = entry
        return True, principal

    # ── Sign in with the identity provider (0.16) ─────────────────────────

    @app.get("/auth/status")
    async def auth_status(request: Request) -> JSONResponse:
        """Whether sign-in exists here and where it starts. Unauthenticated:
        the key panel needs it before anyone is signed in."""
        return JSONResponse({
            "enabled": _oidc is not None,
            "people": _people_sign_in, "invites": _invites,
            "accounts": [{"id": w.id, "name": w.name, "login": f"/auth/{w.id}/login"} for w in _ways.values()],
            "provider": display_name(oidc_config) if _oidc is not None else None,
            "login": "/auth/login" if _oidc is not None else None,
        })

    def _own_page(path: str) -> bool:
        """A page of this ledger, never another site (browsers read a backslash as a slash)."""
        return path.startswith("/") and not path.startswith("//") and "\\" not in path and path.isprintable()

    async def _open_signin(request: Request, person: dict, response: Response, via: str) -> Response:
        """The person is known: start their sign-in and hand the browser its cookie."""
        now, signin_id = time.time(), secrets.token_urlsafe(32)
        lifetime = joining.lasts(person, _signin_rules)[1]
        await request.app.state.store.create_signin(
            signin_id, person["id"], now=now, expires_at=now + lifetime,
            client=_effective_client_host(request))
        scoped = person.get("projects")
        principal = Principal(person["role"], "sso", None, person.get("email") or person.get("name") or person["subject"],
                              person_id=person["id"], signin_id=signin_id,
                              projects=people.sees({**person, "person_id": person["id"]}, members_see_own))
        await _audit(principal, request, "login", person["id"], f"role={person['role']} via {via}"
                     + (f" scope={','.join(scoped)}" if scoped is not None else ""))
        response.set_cookie(
            _SIGNIN_COOKIE, signin_id, max_age=int(lifetime), path="/",
            httponly=True, samesite="lax", secure=_public_base(request).startswith("https"))
        return response

    @app.get("/auth/login")
    async def auth_login(request: Request) -> Response:
        """Start the code flow: remember the PKCE verifier and nonce under a
        one-time state, send the browser to the provider."""
        if _oidc is None:
            raise HTTPException(status_code=404, detail="Sign-in is not configured here.")
        now = time.time()
        for stale in [k for k, v in _auth_states.items() if now - v["created"] > 600]:
            _auth_states.pop(stale, None)
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier, challenge = pkce_pair()
        after = request.query_params.get("next") or "/app"
        if not _own_page(after):
            after = "/app"
        _auth_states[state] = {"verifier": verifier, "nonce": nonce, "created": now, "next": after}
        try:
            url = await _oidc.authorize_url(_public_base(request) + "/auth/callback",
                                            state, nonce, challenge)
        except OIDCError as exc:
            # The person at the browser gets plain words; the detail is for
            # the operator and stays in the server log, never on the page.
            logger.warning("Sign-in unavailable: %s", _one_line(exc))
            return signin_page("Sign-in is not available", "<p>The ledger could not reach the identity provider. Try again "
                               "in a moment. The server log has the detail.</p>", 503, actions=[("Try again", "/auth/login")])
        return RedirectResponse(url, status_code=302)

    @app.get("/auth/callback")
    async def auth_callback(request: Request) -> Response:
        """The provider sends the browser back with a code. Exchange it,
        verify the person, map their groups to a role, open a sign-in."""
        if _oidc is None:
            raise HTTPException(status_code=404, detail="Sign-in is not configured here.")
        q = request.query_params
        pending = _auth_states.pop(q.get("state") or "", None)
        if pending is None or time.time() - pending["created"] > 600:
            await _audit(None, request, "auth_failed", "/auth/callback",
                         "sign-in state unknown or expired", actor_source="rejected")
            return signin_page("This sign-in has expired", "<p>It took more than ten minutes, or was already used.</p>", 400,
                               actions=[("Start again", "/auth/login")])
        if q.get("error"):
            await _audit(None, request, "auth_failed", "/auth/callback",
                         f"provider error: {q.get('error')}", actor_source="rejected")
            return signin_page("The identity provider said no", f"<p>{_htmllib.escape(q.get('error') or '')}: "
                               f"{_htmllib.escape(q.get('error_description') or '')}</p>", 400, actions=[("Try again", "/auth/login")])
        try:
            who = await _oidc.sign_in(q.get("code") or "", pending["verifier"], pending["nonce"],
                                      _public_base(request) + "/auth/callback")
        except OIDCError as exc:
            await _audit(None, request, "auth_failed", "/auth/callback", str(exc)[:200],
                         actor_source="rejected")
            return signin_page("Sign-in did not complete", "<p>The ledger could not verify the sign-in. The audit trail has "
                               "the detail.</p>", 400, actions=[("Try again", "/auth/login")])
        label = who.get("email") or who.get("name") or who["subject"]
        if who["role"] is None:
            await _audit(None, request, "auth_refused", label,
                         f"no role for groups {', '.join(who['groups']) or '(none)'}",
                         actor_source="rejected")
            groups = ", ".join(who["groups"]) or "no groups"
            return signin_page(
                "You do not have access yet",
                f"<p>Your sign-in worked, but this account has no role in this ledger. The identity provider reports "
                f"these groups: <b>{_htmllib.escape(groups)}</b>.</p><p>Ask the ledger's administrator to map one of them to "
                f"a role (<code>AGENTICLEDGER_OIDC_ROLE_MAP</code>), then sign in again.</p>", 403,
                account=(f"Signed in with {display_name(oidc_config)} as", label), actions=[("Sign in again", "/auth/login")])
        now = time.time()
        person = await request.app.state.store.upsert_person(
            oidc_config.issuer, who["subject"], email=who.get("email"), name=who.get("name"),
            role=who["role"], groups=who["groups"], projects=who.get("projects"), now=now)
        if person.get("removed_at"):
            await _audit(None, request, "auth_refused", label, "removed from this ledger",
                         actor_source="rejected")
            return signin_page("Your access was removed", "<p>You were removed from this ledger. An administrator can let "
                               "you back in.</p>", 403,
                               account=(f"Signed in with {display_name(oidc_config)} as", label))
        return await _open_signin(request, person, RedirectResponse(pending["next"], status_code=302),
                                  display_name(oidc_config))

    @app.post("/auth/logout")
    async def auth_logout(request: Request) -> Response:
        """End this sign-in: the row is revoked, the cookie cleared."""
        principal = await _signin_principal(request)
        if principal is not None and principal.signin_id:
            await _audit(principal, request, "logout", principal.person_id, "signed out")
            await request.app.state.store.revoke_signin(principal.signin_id, time.time())
            _signin_cache.pop(principal.signin_id, None)
        response = JSONResponse({"signed_out": principal is not None})
        response.delete_cookie(_SIGNIN_COOKIE, path="/")
        return response

    @app.get("/api/people")
    async def api_people(request: Request) -> JSONResponse:
        """Everyone the identity provider has signed in, with the role their
        groups grant and how many sign-ins are alive (admin)."""
        await _require_fleet(request, ROLE_ADMIN)
        rows = await request.app.state.store.list_people()
        keys = Counter(t["person_id"] for t in await request.app.state.store.list_tokens()
                       if t.get("person_id") and not t.get("revoked_at")
                       and (t.get("expires_at") is None or t["expires_at"] > time.time()))
        return JSONResponse([{**signin_row(r), "active_signins": r.get("active_signins", 0), "active_keys": keys[r["id"]],
                              "joined_by": joining.joined_by(r)}
                             for r in rows])

    @app.post("/api/people/{person_id}/signout")
    async def api_person_signout(person_id: str, request: Request) -> JSONResponse:
        """Sign one person out everywhere, now (admin). Their next visit
        goes back through the identity provider."""
        principal = await _require_fleet(request, ROLE_ADMIN)
        person = await request.app.state.store.get_person(person_id)
        if person is None:
            raise HTTPException(status_code=404, detail="person not found")
        await _audit(principal, request, "signout_all", person_id,
                     f"{person.get('email') or person.get('name')} signed out everywhere")
        ended = await request.app.state.store.revoke_signins_for(person_id, time.time())
        _forget_signins(person_id)
        return JSONResponse({"person_id": person_id, "signins_ended": ended})

    def _forget_signins(person_id: str) -> None:
        for key in [k for k, (row, _) in _signin_cache.items() if row.get("person_id") == person_id]:
            _signin_cache.pop(key, None)

    people.install(app, _require, _require_fleet, _audit, _forget_signins, personal_keys)
    joining.install(app, ways=_ways, invites=_invites, require_fleet=_require_fleet, audit=_audit,
                    same_origin=_same_origin, public_base=_public_base, open_signin=_open_signin,
                    forget=_forget_signins, state_ok=_own_page)

    @app.post("/api/ws/ticket")
    async def api_ws_ticket(request: Request) -> JSONResponse:
        """A short-lived, single-use ticket for the live-events socket. A
        browser cannot put a header on a websocket handshake, so the
        credential is presented here, in a header, and the socket URL
        carries only this ticket: worthless after one use or one minute."""
        principal = await _require(request, ROLE_VIEWER)
        tickets: dict = request.app.state.ws_tickets
        now = time.time()
        for stale in [t for t, (_, exp) in tickets.items() if exp <= now]:
            tickets.pop(stale, None)
        if len(tickets) >= _WS_TICKET_MAX:
            oldest = min(tickets, key=lambda t: tickets[t][1])
            tickets.pop(oldest, None)
        ticket = secrets.token_urlsafe(32)
        tickets[ticket] = (principal if _auth_enabled else None, now + _WS_TICKET_TTL)
        return JSONResponse({"ticket": ticket, "expires_in": int(_WS_TICKET_TTL)})

    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket) -> None:
        # Live events carry call metadata (session ids, status codes) — require
        # the same credential as the dashboard when auth is configured. Closing
        # before accept rejects the handshake with 1008 (policy violation).
        # The credential is a ticket from POST /api/ws/ticket or a header;
        # a key in the query string is refused like everywhere else.
        if _key_in_url(websocket):
            await websocket.close(code=1008, reason="key in URL not accepted")
            return
        ticketed, ticket_principal = _redeem_ws_ticket(websocket.query_params.get("ticket"))
        # With a configured key and no browser sign-in, a ticket can only
        # come from a request that presented the key, which no other site's
        # page can do. The page's address then proves nothing more, and a
        # proxy that rewrites Host must not cost such a dashboard its live
        # updates. Everywhere else the browser sends its credential by
        # itself (loopback trust, the sign-in cookie), so the page must be
        # the ledger's own.
        key_ticket = (ticketed and bool(_api_key) and _oidc is None
                      and not (ticket_principal and ticket_principal.source == "sso"))
        if not key_ticket and not _same_site_browser(websocket):
            seen = (websocket.headers.get("origin"), websocket.headers.get("host"))
            if seen not in _ws_refusals_logged and len(_ws_refusals_logged) < 32:
                _ws_refusals_logged.add(seen)
                logger.warning(
                    "Live updates refused: the page at %s does not match the address this "
                    "ledger was reached at (Host %s). If the dashboard sits behind a reverse "
                    "proxy, pass the Host header through or set AGENTICLEDGER_PUBLIC_URL to "
                    "the dashboard's address.", *(str(v).replace("\n", " ")[:200] for v in seen))
            await websocket.close(code=1008, reason="cross-origin socket refused")
            return
        if not _auth_enabled and not (ticketed or _open_access_allowed(websocket)):
            await websocket.close(code=4401)
            return
        principal = ticket_principal
        if _auth_enabled:
            if not ticketed:
                principal = await _authenticate(websocket)
            if principal is None or not role_satisfies(principal.role, ROLE_VIEWER):
                await websocket.close(code=1008)
                return
        websocket.state.scoped = principal is not None and principal.projects is not None
        await broadcaster.connect(websocket)
        try:
            while True:
                await websocket.receive_text()  # keep-alive; client sends pings
        except WebSocketDisconnect:
            broadcaster.disconnect(websocket)

    # ── API ──────────────────────────────────────────────────────────────────

    def _anatomy_row(c: dict) -> dict:
        tools = c.get("tool_calls") or []
        if isinstance(tools, str):
            with suppress(Exception):
                tools = json.loads(tools)
        names = []
        paths = []
        for t in tools if isinstance(tools, list) else []:
            if not isinstance(t, dict):
                continue
            name = t.get("name") or (t.get("function") or {}).get("name")
            if name:
                names.append(str(name))
            # File-like arguments, so the stage can show which file a call
            # touched without shipping the arguments themselves.
            args = t.get("arguments")
            if args is None:
                args = (t.get("function") or {}).get("arguments")
            if isinstance(args, str):
                with suppress(Exception):
                    args = json.loads(args)
            if isinstance(args, dict):
                for key in ("path", "file", "filename", "file_path", "filepath"):
                    val = args.get(key)
                    if isinstance(val, str) and val and val not in paths:
                        paths.append(val)
        content = c.get("content")
        return {
            "action_id": c.get("action_id"),
            "session_id": c.get("session_id"),
            "iteration": c.get("iteration"),
            "timestamp": c.get("timestamp"),
            "model_id": c.get("model_id"),
            "tokens_in": c.get("tokens_in"),
            "tokens_out": c.get("tokens_out"),
            "cache_read_tokens": c.get("cache_read_tokens"),
            "cache_write_tokens": c.get("cache_write_tokens"),
            "cost_usd": c.get("cost_usd"),
            "budget_estimate_usd": c.get("budget_estimate_usd"),
            "latency_ms": c.get("latency_ms"),
            "stop_reason": c.get("stop_reason"),
            "status_code": c.get("status_code"),
            "loop_flags": c.get("loop_flags"),
            "tools": names,
            "paths": paths,
            "has_text": bool(content and str(content).strip()),
            # A 429 can be the provider's rate limit or the ledger's own
            # refusal; the record says which, so the dashboard can too.
            "wall": str(c.get("error_detail") or "").startswith("blocked:"),
            "stream_error": is_stream_error(c.get("error_detail")),
        }

    def _annotate_labels(rows: list, labels: dict, key: str,
                         rules: Optional[dict] = None,
                         run_projects: Optional[dict] = None) -> list:
        for r in rows:
            lab = labels.get(r.get(key)) or {}
            r["label"] = lab.get("name")
            r["pinned"] = bool(lab.get("pinned"))
            r["project"] = lab.get("project")
            r["budget_usd"] = lab.get("budget_usd")
            r["icon"] = lab.get("icon")
            r["color"] = lab.get("color")
            r["project_auto"] = False
            # Auto-filing, weakest-to-strongest: a session inherits its
            # run's project (filing a loop files its sessions), an app
            # binding files matching work, and a hand-assigned project on
            # the row itself always wins. Computed at read time, so it
            # applies retroactively and un-applies when rules change.
            if r["project"] is None:
                auto = None
                if rules:
                    auto = rules.get(r.get("app_id") or "")
                if auto is None and run_projects:
                    auto = run_projects.get(r.get("run_id") or "")
                if auto:
                    r["project"] = auto
                    r["project_auto"] = True
        return rows

    class _Scope:
        """What a request may see. `projects` None means everything the role
        allows (keys, the master key, the open local dashboard, unscoped
        people). A scoped person sees exactly their projects; work filed
        under no project is invisible to them (the operator's decision,
        taken in 0.16). Built once per request with the
        three label sources loaded, so every check is a dict lookup."""

        def __init__(self, projects, labels_session: dict, labels_run: dict,
                     rules: dict):
            self.projects = None if projects is None else frozenset(projects)
            self._sessions = labels_session
            self._runs = labels_run
            self._rules = rules

        @property
        def unscoped(self) -> bool:
            return self.projects is None

        def project_of(self, row: dict) -> Optional[str]:
            """A row's project by the same rule the sidebar files by: the
            row's own label, else its app's binding, else its run's
            label. Works for sessions, runs, calls and totals rows."""
            sid = row.get("session_id")
            rid = row.get("run_id")
            own = None
            if sid:
                own = self._sessions.get(sid)
            elif rid:
                own = self._runs.get(rid)
            if own:
                return own
            bound = self._rules.get(row.get("app_id") or "")
            if bound:
                return bound
            if sid and rid:
                return self._runs.get(rid)
            return None

        def allows_project(self, project: Optional[str]) -> bool:
            return self.unscoped or (project is not None and project in self.projects
                                     and not project.startswith(people.OWN))

        def mine(self, row: dict) -> bool:
            """Made with this person's own key, and this person sees their own work."""
            person = row.get("person_id")
            return bool(person) and not self.unscoped and people.OWN + person in self.projects

        def allows_row(self, row: dict) -> bool:
            return self.unscoped or self.mine(row) or self.allows_project(self.project_of(row))

        def filed(self, calls: list) -> bool:
            return self.unscoped or all(self.allows_project(self.project_of(c)) for c in calls)

        def part(self, calls: list, rows: list) -> list:
            """Of what other sources recorded under a session, the rows this
            person may see. Anyone can write any session's name, so in a
            session seen only because its calls are one's own, only one's
            own rows are shown."""
            return rows if self.unscoped or (calls and self.filed(calls)) else self.keep(rows)

        def keep(self, rows: list) -> list:
            return rows if self.unscoped else [r for r in rows if self.allows_row(r)]

        def allows_calls(self, calls: list) -> bool:
            return self.unscoped or all(self.allows_row(call) for call in calls)

        async def keep_groups(self, store, kind, rows):
            if self.unscoped:
                return rows
            visible = self.keep(rows)
            if not visible:
                return []
            key = f"{kind}_id"
            hidden = await store.hidden_groups(kind, [r[key] for r in visible], self.projects)
            return [r for r in visible if r[key] not in hidden]

        async def allows_group(self, store, kind: str, ref: str) -> bool:
            if self.unscoped:
                return True
            if kind == "session":
                calls = await store.get_session(ref)
                if calls or self.allows_row({"session_id": ref}):
                    return self.allows_calls(calls)
                return bool(self.keep([*await store.get_agent_events(ref), *await store.get_gateway_calls(ref)]))
            run = await store.get_run(ref)
            return run is not None and bool(await self.keep_groups(store, "run", [run]))

    async def _scope_for(request: Request, principal: Principal, *, with_labels=False) -> "_Scope":
        if principal.projects is None and not with_labels:
            return _Scope(None, {}, {}, {})
        store = request.app.state.store
        assigned = await store.project_assignments()
        return _Scope(principal.projects, assigned["session"], assigned["run"],
                      await store.get_project_rules())

    async def _run_in_scope(request: Request, principal: Principal, run_id: str) -> dict:
        """The run, when it exists and the person may see it; 404 otherwise,
        the same answer for both so existence is not revealed."""
        store = request.app.state.store
        run = await store.get_run(run_id)
        visible = await _scope_for(request, principal)
        if run is None or not await visible.keep_groups(store, "run", [run]):
            raise HTTPException(status_code=404, detail="run_id not found")
        return run

    async def _project_session_scope(store, principal: Principal, since_ts: float, project: str,
                                     *, models_only: bool = False) -> tuple[Optional[list[str]], list]:
        """Apply the viewer's scope and optional project/run filter together.

        Only scoped reports need an ID list. Accumulate project totals as
        sessions arrive so even a large history needs no list of session rows.
        """
        scoped = bool(project) or principal.projects is not None
        if models_only and not scoped:
            return None, []

        assigned = await store.project_assignments()
        rules = await store.get_project_rules()
        scope = _Scope(principal.projects, assigned["session"], assigned["run"], rules)
        run_id = project[4:] if project.startswith("run:") else None
        candidates = None
        own = any(p.startswith(people.OWN) for p in principal.projects or ())
        if run_id is None and not (rules or assigned["run"] or own):
            # Without inheritance the labels alone determine membership.
            # Don't group every call just to find a handful of filed traces.
            # A person's own work needs no label, so it is looked up below.
            candidates = [sid for sid, name in assigned["session"].items()
                          if scope.allows_project(name) and (not project or name == project)]
            if not candidates or models_only:
                # [] is no access, None is the entire ledger.
                return (candidates if scoped else None), []

        ids = [] if scoped else None
        projects: dict = {}
        async for st in store.iter_report_sessions(since_ts, totals=not models_only,
                                                   session_ids=candidates,
                                                   projects=principal.projects if candidates is None else None):
            resolved = scope.project_of(st)
            if not scope.allows_row(st):
                continue
            if run_id is not None:
                if st.get("run_id") != run_id:
                    continue
            elif project and resolved != project:
                continue
            if ids is not None:
                ids.append(st["session_id"])
            if not resolved or models_only:
                continue
            agg = projects.setdefault(resolved, {
                "project": resolved, "call_count": 0, "session_count": 0, "unpriced_calls": 0,
                "cost_usd": 0.0, "estimated_cost_usd": 0.0, "error_count": 0, "blocked_count": 0})
            agg["call_count"] += st["call_count"]
            agg["unpriced_calls"] += st["unpriced_calls"]
            agg["session_count"] += 1
            agg["cost_usd"] += float(st["cost_usd"] or 0)
            agg["estimated_cost_usd"] += float(st.get("estimated_cost_usd") or 0)
            agg["error_count"] += int(st["error_count"] or 0)
            agg["blocked_count"] += int(st["blocked_count"] or 0)
        return ids, sorted(projects.values(), key=lambda p: -p["cost_usd"])

    # ── Complete history (#122) ──────────────────────────────────────────
    _PAGE_MAX = 500

    def _page_params(request: Request) -> tuple[int, int]:
        try:
            limit = int(request.query_params.get("limit", 50))
            offset = int(request.query_params.get("offset", 0))
        except ValueError:
            raise HTTPException(status_code=400,
                                detail="limit and offset must be integers") from None
        if limit < 1 or limit > _PAGE_MAX or not 0 <= offset < 2**63:
            raise HTTPException(status_code=400,
                                detail=f"limit must be 1..{_PAGE_MAX} and offset >= 0")
        return limit, offset

    def _time_param(request: Request, name: str) -> Optional[datetime.datetime]:
        raw = request.query_params.get(name)
        if not raw:
            return None
        # An unencoded "+02:00" offset arrives as a space: read it as the
        # plus it was, rather than failing a hand-typed URL.
        raw = raw.strip().replace(" ", "+").replace("Z", "+00:00")
        try:
            parsed = datetime.datetime.fromisoformat(raw)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"{name} must be an ISO date or datetime, e.g. 2026-09-01 "
                       "or 2026-09-01T08:00:00Z") from None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed

    async def _history(request: Request, kind: str) -> JSONResponse:
        principal = await _require(request, ROLE_VIEWER)
        limit, offset = _page_params(request)
        q = dict(request.query_params)
        since, until = _time_param(request, "since"), _time_param(request, "until")
        cursor = None
        if "cursor" in q:
            if "offset" in q:
                raise HTTPException(status_code=400, detail="use either cursor or offset")
            try:
                cursor = Cursor.decode(q["cursor"], kind)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from None
        status = (q.get("status") or "").strip().lower()
        if kind == "run" and status and status not in (
                "running", "flagged", "complete", "ended", "stopped"):
            raise HTTPException(status_code=400,
                                detail="status must be one of running, flagged, complete, "
                                       "ended, stopped")
        q["status"] = status
        page = History(kind, q, principal.projects, limit, offset, cursor,
                       since.timestamp() if since else None,
                       until.timestamp() if until else None, time.time() - loop_run_gap_seconds)
        rows, total, more, agents = await request.app.state.store.history(page)
        headers = {"X-Total-Count": str(total), "X-Limit": str(limit),
                   "X-Offset": str(cursor.position if cursor else offset)}
        if more:
            headers["X-Next-Offset"] = str(more.position)
            headers["X-Next-Cursor"] = more.encode(kind)
        if page.agents:
            headers["X-Palette-Agents"] = json.dumps(agents, ensure_ascii=True)
        return JSONResponse(rows, headers=headers)

    @app.get("/api/sessions")
    async def api_sessions(request: Request) -> JSONResponse:
        """Filter sessions by project, run_id, model, since, until and q.
        Continue with X-Next-Cursor or use limit and offset."""
        return await _history(request, "session")

    @app.get("/api/runs")
    async def api_runs(request: Request) -> JSONResponse:
        """Filter runs by project, status, model, since, until and q.
        Continue with X-Next-Cursor or use limit and offset."""
        return await _history(request, "run")

    @app.post("/api/runs/{run_id}/end")
    async def api_run_end(run_id: str, request: Request) -> JSONResponse:
        """The runner's exit signal: marks the run ended immediately instead
        of waiting for the inactivity window. Idempotent."""
        principal = await _require(request, ROLE_EDITOR)
        store = request.app.state.store
        await _run_in_scope(request, principal, run_id)
        await _audit(principal, request, "run_end", run_id, "runner exit signal")
        await store.mark_run_ended(run_id, time.time())
        return JSONResponse({"run_id": run_id, "status": "ended"})

    async def refresh_stop(state):
        marker = (await state.store.get_labels("fleet")).get("stop")
        if marker and not state.calls_stopped:
            state.stop_generation += 1
        state.calls_stopped = {"by": marker.get("name"), "since": marker.get("updated_at")} if marker else None

    @app.get("/api/stop")
    async def api_stop_state(request: Request) -> JSONResponse:
        """Is stop all calls engaged, by whom, since when."""
        principal = await _require(request, ROLE_VIEWER)
        if distributed:
            await refresh_stop(request.app.state)
        stop = request.app.state.calls_stopped
        return JSONResponse({
            "calls_stopped": bool(stop),
            "can_control": principal.projects is None and role_satisfies(principal.role, ROLE_EDITOR),
            "by": (stop or {}).get("by") if principal.projects is None else None,
            "since": _iso(stop["since"]) if stop and stop.get("since") else None,
        })

    @app.post("/api/stop")
    async def api_stop_all(request: Request) -> JSONResponse:
        """Stop all calls: the fleet-wide emergency stop. Every LLM call is
        refused at the wall until lifted, recorded, with the reason and
        the lift named in the answer. Persisted, so a restart cannot lift
        it quietly. Idempotent: the first operator's name and time stay."""
        principal = await _require_fleet(request, ROLE_EDITOR)
        await _audit(principal, request, "stop_all", None,
                     "stop all calls engaged: every call refused at the wall")
        if distributed:
            await refresh_stop(request.app.state)
        if not request.app.state.calls_stopped:
            who = _operator_name(principal)
            await request.app.state.store.set_label("fleet", "stop", name=who)
            request.app.state.calls_stopped = {"by": who, "since": time.time()}
            # Lifting the stop allows new work, never the tail of an old batch.
            request.app.state.stop_generation += 1
            with suppress(Exception):
                await broadcaster.broadcast({"type": "calls_stopped", "calls_stopped": True})
        return await api_stop_state(request)

    @app.delete("/api/stop")
    async def api_resume_all(request: Request) -> JSONResponse:
        """Lift stop all calls. Idempotent."""
        principal = await _require_fleet(request, ROLE_EDITOR)
        await _audit(principal, request, "resume_all", None, "stop all calls lifted")
        await request.app.state.store.delete_label("fleet", "stop")
        request.app.state.calls_stopped = None
        with suppress(Exception):
            await broadcaster.broadcast({"type": "calls_stopped", "calls_stopped": False})
        return await api_stop_state(request)

    @app.get("/api/sessions/{session_id}/loop-block")
    async def api_loop_block_state(session_id: str, request: Request) -> JSONResponse:
        """Whether the loop circuit breaker is holding this session, and why.
        Live tracker state: what the wall would do to the next call."""
        principal = await _require(request, ROLE_VIEWER)
        scope = await _scope_for(request, principal)
        if not await scope.allows_group(request.app.state.store, "session", session_id):
            raise HTTPException(status_code=404, detail="session_id not found")
        reason = _loop_tracker.check_block(session_id) if _loop_action == "block" else None
        return JSONResponse({"session_id": session_id, "blocked": bool(reason),
                             "reason": reason})

    @app.delete("/api/sessions/{session_id}/loop-block")
    async def api_loop_block_lift(session_id: str, request: Request) -> JSONResponse:
        """Lift a loop block without a restart: the guards re-arm from now,
        so the same loop trips the wall again only by repeating itself."""
        principal = await _require(request, ROLE_EDITOR)
        scope = await _scope_for(request, principal)
        if not await scope.allows_group(request.app.state.store, "session", session_id):
            raise HTTPException(status_code=404, detail="session_id not found")
        await _audit(principal, request, "loop_block_lift", session_id,
                     "loop guard lifted; guards re-armed from now")
        if leader:
            async with _session_lock(session_id):
                before = _loop_tracker.checkpoint(session_id)
                lifted = _loop_tracker.lift_block(session_id)
                if before:
                    try:
                        await request.app.state.store.lift_checkpoint(session_id, _loop_tracker.checkpoint(session_id))
                    except BaseException:
                        _loop_tracker.restore(session_id, before)
                        raise
        else:
            lifted = _loop_tracker.lift_block(session_id)
        return JSONResponse({"session_id": session_id, "lifted": lifted, "blocked": False})

    @app.post("/api/runs/{run_id}/stop")
    async def api_run_stop(run_id: str, request: Request) -> JSONResponse:
        """The kill switch: refuse this run's further calls at the wall
        until resumed. The run keeps its history; nothing is deleted."""
        principal = await _require(request, ROLE_EDITOR)
        store = request.app.state.store
        await _run_in_scope(request, principal, run_id)
        await _audit(principal, request, "run_stop", run_id,
                     "operator kill switch engaged")
        await store.set_label("stopped", run_id, name="operator")
        request.app.state.stopped_runs.add(run_id)
        return JSONResponse({"run_id": run_id, "status": "stopped"})

    @app.delete("/api/runs/{run_id}/stop")
    async def api_run_resume(run_id: str, request: Request) -> JSONResponse:
        """Lift the kill switch. Idempotent."""
        principal = await _require(request, ROLE_EDITOR)
        if principal.projects is not None:
            await _run_in_scope(request, principal, run_id)
        await _audit(principal, request, "run_resume", run_id,
                     "operator kill switch lifted")
        await request.app.state.store.delete_label("stopped", run_id)
        request.app.state.stopped_runs.discard(run_id)
        return JSONResponse({"run_id": run_id, "status": "resumed"})

    @app.post("/api/redetect")
    async def api_redetect(request: Request) -> JSONResponse:
        """Re-run framework detection over history. When the detector
        learns a new framework, calls captured before that knowledge sit
        as "(unattributed)"; this fills them in. Gaps only: attribution
        set at capture time is never overwritten, and the pass is
        idempotent (a second run finds nothing left to name)."""
        principal = await _require_fleet(request, ROLE_EDITOR)
        store = request.app.state.store
        examined = updated = 0
        by_framework: dict[str, int] = {}
        cursor = None
        while True:
            # Cursor sweep, not first-page-forever: thousands of
            # undetectable rows in front must not hide detectable ones
            # behind them, and strict cursor advance guarantees the loop
            # terminates after visiting every gap row exactly once.
            batch = await store.get_unattributed_calls(limit=500, after=cursor)
            if not batch:
                break
            for row in batch:
                examined += 1
                body = {"system": row.get("system_prompt") or "",
                        "messages": row.get("messages") or []}
                found = detect_agent({}, body)
                if found["framework"] or found["agent_name"]:
                    await store.update_attribution(
                        row["action_id"], found["framework"], found["agent_name"])
                    updated += 1
                    if found["framework"]:
                        by_framework[found["framework"]] = (
                            by_framework.get(found["framework"], 0) + 1
                        )
            cursor = (batch[-1]["timestamp"], batch[-1]["action_id"])
        await _audit(principal, request, "redetect", "-",
                     f"re-ran detection: {updated} of {examined} calls newly attributed")
        return JSONResponse({"examined": examined, "updated": updated,
                             "by_framework": by_framework})

    @app.put("/api/labels/{scope}/{ref_id}")
    async def api_set_label(scope: str, ref_id: str, request: Request) -> JSONResponse:
        """Name, pin, or file a session/run under a project — ids stay
        stable underneath; only the provided fields change."""
        principal = await _require(request, ROLE_EDITOR)
        if scope not in ("session", "run"):
            raise HTTPException(status_code=400, detail="scope must be session or run")
        visible = await _scope_for(request, principal)
        if not await visible.allows_group(request.app.state.store, scope, ref_id):
            raise HTTPException(status_code=404, detail=f"{scope} not found")
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        for field, limit in (("name", 120), ("project", 60)):
            val = payload.get(field)
            if val is not None and (not isinstance(val, str) or len(val) > limit):
                raise HTTPException(status_code=400,
                                    detail=f"{field} must be a string ≤ {limit} chars")
        people.not_reserved(payload.get("project") or "")
        if payload.get("project") and not visible.allows_project(payload["project"]):
            raise HTTPException(status_code=403,
                                detail="You can file work only under a project in your scope.")
        if "pinned" in payload and not isinstance(payload["pinned"], bool):
            raise HTTPException(status_code=400, detail="pinned must be true/false")
        budget = payload.get("budget_usd")
        if budget is not None:
            if type(budget) not in (int, float) or not 0 <= budget <= 1_000_000:
                raise HTTPException(status_code=400,
                                    detail="budget_usd must be a number between 0 and 1000000 (0 clears it)")
            if scope != "run":
                raise HTTPException(status_code=400,
                                    detail="budget_usd applies to runs only")
        # Picker marks: a name from the fixed list, or "" to clear. The
        # list lives in marks.py and the dashboard mirrors it.
        for field, allowed in (("icon", LABEL_ICONS), ("color", LABEL_COLORS)):
            val = payload.get(field)
            if val is not None and (not isinstance(val, str)
                                    or (val != "" and val not in allowed)):
                raise HTTPException(
                    status_code=400,
                    detail=f"{field} must be one of: {', '.join(allowed)} (\"\" clears it)")
        # Record before the effect: strict mode refuses what it cannot record.
        await _audit(principal, request, "set_label", f"{scope}:{ref_id}",
                     json.dumps({k: payload[k]
                                 for k in ("name", "pinned", "project", "budget_usd",
                                           "icon", "color")
                                 if k in payload}))
        row = await request.app.state.store.set_label(
            scope, ref_id,
            name=payload.get("name"),
            pinned=payload.get("pinned"),
            project=payload.get("project"),
            budget_usd=budget,
            icon=payload.get("icon"),
            color=payload.get("color"),
        )
        if scope == "run" and budget is not None:
            state = request.app.state
            state.run_spend.pop(ref_id, None)
            state.ceiling_alerted.discard(ref_id)
            if budget:
                state.run_ceilings[ref_id] = float(budget)
                await _run_spent(request.app, ref_id)
            else:
                state.run_ceilings.pop(ref_id, None)
        return JSONResponse(row)

    @app.get("/api/projects")
    async def api_projects(request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_VIEWER)
        store = request.app.state.store
        rules = await store.get_project_rules()
        # No row filing to resolve here. The principal's project set suffices.
        projects = await store.list_projects()
        if principal.projects is not None:
            projects = [p for p in projects if p in principal.projects]
        visible = set(projects)
        bound = {proj: app_id for app_id, proj in rules.items() if proj in visible}
        return JSONResponse({
            "projects": projects,
            "bindings": bound,   # project → app id it auto-files from
        })

    @app.post("/api/projects")
    async def api_create_project(request: Request) -> JSONResponse:
        """Declare a project before anything is filed under it — optionally
        bound to an app id so matching sessions and runs file themselves."""
        principal = await _require(request, ROLE_EDITOR)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        name = str(payload.get("name") or "").strip()
        if not name or len(name) > 60:
            raise HTTPException(status_code=400,
                                detail="name must be 1-60 characters")
        app_id = payload.get("app_id")
        if app_id is not None and (not isinstance(app_id, str) or len(app_id) > 120):
            raise HTTPException(status_code=400, detail="app_id must be a short string")
        people.not_reserved(name)
        if principal.projects is not None:
            if name not in principal.projects:
                raise HTTPException(status_code=403, detail="Project outside your scope")
            # An app binding retroactively moves calls across project boundaries.
            if app_id or name in (await request.app.state.store.get_project_rules()).values():
                raise HTTPException(status_code=403, detail="App bindings require an unscoped editor")
        await _audit(principal, request, "create_project", name,
                     f"app_id={app_id or '-'}")
        await request.app.state.store.set_label(
            "project", name, name=(app_id.strip() if app_id else None))
        return JSONResponse({"project": name, "app_id": app_id or None},
                            status_code=201)

    @app.put("/api/projects/{name}")
    async def api_rename_project(name: str, request: Request) -> JSONResponse:
        """Rename a project everywhere — filed sessions and runs, the
        declared marker, and its app binding all follow."""
        principal = await _require(request, ROLE_EDITOR)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        new = str(payload.get("name") or "").strip()
        if not new or len(new) > 60:
            raise HTTPException(status_code=400, detail="name must be 1-60 characters")
        people.not_reserved(new)
        store = request.app.state.store
        if ((principal.projects is not None and name not in principal.projects)
                or name not in await store.list_projects()):
            raise HTTPException(status_code=404, detail="project not found")
        if principal.projects is not None and new not in principal.projects:
            raise HTTPException(status_code=403, detail="Project outside your scope")
        await _audit(principal, request, "rename_project", name, f"→ {new}")
        moved = await store.rename_project(name, new)
        return JSONResponse({"project": new, "moved_labels": moved})

    @app.delete("/api/projects/{name}")
    async def api_delete_project(name: str, request: Request,
                                 purge: bool = False) -> JSONResponse:
        """Delete a project. Default: the project vanishes, its sessions
        survive unfiled. purge=true is the destructive form — every session
        under the project (hand-filed or auto-filed) is deleted, calls and
        all. The response says exactly what happened."""
        principal = await _require(request, ROLE_EDITOR)
        store = request.app.state.store
        scope = await _scope_for(request, principal, with_labels=purge)
        if not scope.allows_project(name) or name not in await store.list_projects():
            raise HTTPException(status_code=404, detail="project not found")
        # Record before the effect (strict mode refuses what it cannot
        # record); the counts land in the reply.
        await _audit(principal, request, "delete_project", name,
                     f"requested purge={purge}")
        session_ids = []
        counts = {"calls_deleted": 0, "events_deleted": 0, "tools_deleted": 0, "gateway_calls_deleted": 0}
        if purge:
            await _flush_prior_captures()
            # Resolve membership before removing any filing rules. A project
            # can include older sessions and traces backed entirely by events.
            session_ids = [row["session_id"] for row in await store.session_filing_keys()
                           if scope.project_of(row) == name]
            if session_ids:
                if await store.hidden_groups("session", session_ids, {name}):
                    raise HTTPException(status_code=409, detail="File mixed sessions before purging this project")
                async with _erasure_lock:
                    counts = await store.delete_sessions(session_ids)
                    gateway.clear()
        unfiled = await store.unfile_project(name)
        return JSONResponse({"project": name, "purged": purge,
                             "sessions_deleted": len(session_ids),
                             "labels_unfiled": unfiled, **counts})

    # ── Settings you can change from the dashboard ───────────────────────
    # The page writes the same config file `agenticledger config set` does,
    # then offers one restart. Environment variables still win over the
    # file, and a row says so when they do; secrets are written but never
    # echoed back.

    def _config_key_for(env: Optional[str], key_hint: str) -> Optional[str]:
        from ..config import _KEY_MAP
        if env:
            for section, keys in _KEY_MAP.items():
                for name, var in keys.items():
                    if var == env:
                        return f"{section}.{name}"
        hint = (key_hint or "").strip()
        if hint.startswith("["):
            section, _, rest = hint[1:].partition("]")
            name = rest.strip().split()[0] if rest.strip() else ""
            if name and section in _KEY_MAP and name in _KEY_MAP[section]:
                return f"{section}.{name}"
        return None

    def _is_secret_key(dotted: Optional[str]) -> bool:
        if not dotted:
            return False
        name = dotted.split(".", 1)[-1]
        if name.endswith("_file") or name in ("oidc_client_id", "oidc_groups_claim"):
            return False
        return any(part in name for part in ("key", "secret"))

    _CHOICES = {
        "budgets.action": ["block", "warn", "both"],
        "budgets.status": ["429", "402"],
        "budgets.unpriced": ["allow", "refuse"],
        "capture.level": ["full", "metadata"],
        "capture.async": ["true", "false"],
        "loops.action": ["warn", "block", "off"],
        "alerts.format": ["auto", "generic", "slack", "discord", "pagerduty"],
        "audit.strict": ["true", "false"],
        "audit.stdout": ["true", "false"],
        "audit.enabled": ["true", "false"],
        "proxy.telemetry_calls": ["true", "false"],
        "proxy.stream_usage": ["on", "keep", "off"],
        # Anything else may not be an address this machine has, and a ledger
        # that cannot bind does not come back from a restart.
        "proxy.host": ["127.0.0.1", "0.0.0.0"],
    }

    def _config_target() -> "Path":
        """The file the running proxy loaded, else the one every directory
        falls back to; never a file the running proxy is not reading."""
        from ..config import loaded_path
        return loaded_path or (Path.home() / ".agenticledger" / "config.toml")

    @app.get("/api/config")
    async def api_config(request: Request) -> JSONResponse:
        """The config file in effect and what it holds (secrets masked),
        plus whether changes are waiting on a restart."""
        await _require_fleet(request, ROLE_ADMIN)
        from ..config import _KEY_MAP, loaded_path
        target = _config_target()
        values: dict[str, str] = {}
        if target.is_file():
            try:
                data = _toml_loads(target.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            for section, keys in data.items():
                if not isinstance(keys, dict):
                    continue
                for name, raw in keys.items():
                    dotted = f"{section}.{name}"
                    if section in _KEY_MAP and name in _KEY_MAP[section]:
                        values[dotted] = "set (hidden)" if _is_secret_key(dotted) else str(raw)
        return JSONResponse({
            "path": str(target), "exists": target.is_file(),
            "loaded": loaded_path is not None and loaded_path == target,
            "restart_required": bool(getattr(app.state, "config_dirty", False)),
            "values": values,
        })

    @app.put("/api/config")
    async def api_config_set(request: Request) -> JSONResponse:
        """Set one key in the config file (null clears it). Takes effect on
        the next restart; the answer says so, and says when an environment
        variable will keep winning."""
        principal = await _require_fleet(request, ROLE_ADMIN)
        if leader:
            raise HTTPException(409, "Update tenant configuration through the deployment.")
        from ..config import _split_key, applied_from_file, set_value
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        dotted = str(payload.get("key") or "").strip()
        value = payload.get("value")
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise HTTPException(status_code=400, detail="value must be a string, number, boolean or null")
        try:
            section, name = _split_key(dotted)
        except SystemExit as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if section == "env":
            raise HTTPException(status_code=400, detail="set a named key, not the [env] escape hatch")
        text = None if value is None else (str(value).lower() if isinstance(value, bool) else str(value))
        choices = _CHOICES.get(dotted)
        if text is not None and choices and text.strip().lower() not in choices:
            raise HTTPException(status_code=400,
                                detail=f"{dotted} must be one of: {', '.join(choices)}")
        if text is not None and not text.strip():
            text = None
        if dotted == "proxy.upstream_timeout" and text is not None and parse_upstream_timeout(text.strip()) is None:
            raise HTTPException(status_code=400, detail=UPSTREAM_TIMEOUT_RULE)
        from ..config import _KEY_MAP
        env = _KEY_MAP[section][name]
        secret = _is_secret_key(dotted)
        await _audit(principal, request, "config_set", dotted,
                     "cleared" if text is None else ("set (hidden)" if secret else f"set to {text[:120]}"))
        target = set_value(dotted, text.strip() if text else None, path=str(_config_target()))
        app.state.config_dirty = True
        env_wins = env in os.environ and env not in applied_from_file
        return JSONResponse({
            "key": dotted, "value": ("set (hidden)" if secret and text else text),
            "path": str(target), "restart_required": True, "env_wins": env_wins,
            "env": env,
        })

    @app.post("/api/pricing/reprice")
    async def api_pricing_reprice(request: Request) -> JSONResponse:
        """Price the calls that were recorded before their model had a
        price: a new pack entry, an override, or a refreshed pack. Only
        calls with no cost are touched; what is already priced stays."""
        principal = await _require_fleet(request, ROLE_ADMIN)
        from .pricing import compute_cost
        count = await request.app.state.store.reprice_unpriced(compute_cost)
        if count:
            request.app.state.run_spend.clear()
        await _audit(principal, request, "reprice", None,
                     f"{count} call{'s' if count != 1 else ''} priced")
        return JSONResponse({"repriced": count})

    @app.post("/api/restart")
    async def api_restart(request: Request) -> JSONResponse:
        """Restart this ledger in place so the config file is read again.
        The process re-executes itself after the answer is sent; the pid
        and the environment stay, the dashboard polls /health and reloads."""
        principal = await _require_fleet(request, ROLE_ADMIN)
        if leader:
            raise HTTPException(409, "Restart tenant replicas through the deployment.")
        await _audit(principal, request, "restart", None, "restart requested from the dashboard")
        hook = getattr(request.app.state, "restart_hook", None) or _reexec

        async def _later() -> None:
            await asyncio.sleep(0.5)
            with suppress(Exception):
                await _notifier.flush(timeout=3.0)
            hook()

        asyncio.get_running_loop().create_task(_later())
        return JSONResponse({"restarting": True})

    governance.install(app, _require, _audit, _redactor, budget_daily)

    routing.install(app, _require_fleet, _audit)
    universal = Universal(managed_gateway, managed_transport, _auth_enabled, audit_enabled)
    distributed = universal.config.active_active
    if distributed and (leader or not governance.shared or not dsn.startswith(("postgres:", "postgresql:"))
                        or _loop_action == "block" or not _audit_hmac_key or not _ingest_key or not _api_key
                        or len({_api_key, _ingest_key, _audit_hmac_key}) != 3 or not universal.routes):
        raise ValueError("Active-active requires managed routes, PostgreSQL, shared budgets, distinct admin, "
                         "ingest and audit keys, no leader and loop mode warn or off.")
    universal.install(app, _require_fleet, _audit)

    @app.get("/api/gateway")
    async def api_gateway(request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_ADMIN)
        if principal.projects is not None:
            raise HTTPException(403, "Gateway statistics require fleet access.")
        return JSONResponse({
            **gateway.report(), "version": routing.version, "startup": routing.startup_active,
            "automatic": upstream_auto, "ingest_required": bool(_ingest_key),
            "policy": _fleet_policy.as_dict(), "audit_enabled": _audit_enabled,
            "demo": bool(getattr(app.state, "demo_dataset", None)),
            "budget_daily": budget_daily, "budget_action": budget_action,
        }, headers={"Cache-Control": "no-store"})

    @app.delete("/api/gateway/cache")
    async def clear_gateway_cache(request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_ADMIN)
        if principal.projects is not None:
            raise HTTPException(403, "Clearing the gateway cache requires fleet access.")
        await _audit(principal, request, "gateway_cache_clear")
        gateway.clear()
        return JSONResponse({"cleared": True})

    @app.get("/api/settings")
    async def api_settings(request: Request) -> JSONResponse:
        """What is this proxy actually running with? Read-only, admin-only,
        secrets masked — answers "why isn't my budget working?" by looking.
        Each row says where its value came from: the config file, an
        environment variable, or the built-in default."""
        await _require_fleet(request, ROLE_ADMIN)
        from ..config import applied_from_file, find_config, load_attempted, loaded_path

        def src(env_name: Optional[str]) -> str:
            if env_name is None:
                return "default"
            if env_name in applied_from_file:
                return "file"
            if env_name in os.environ:
                return "env"
            return "default"

        def masked_dsn(value: str) -> str:
            try:
                p = urlparse(value)
                if p.password:
                    return value.replace(f":{p.password}@", ":•••@")
            except Exception:
                pass
            return value

        def key_state(present: bool) -> str:
            return "set (hidden)" if present else "not set"

        def row(section: str, label: str, value, env: Optional[str] = None,
                means: str = "", key: str = "", choices: Optional[list] = None) -> dict:
            """One settings row. `means` explains it in plain words and `key`
            names where to set it; the page should not need a translator.
            `config_key` (section.key) is what the dashboard's editor writes;
            None when the row is informational only."""
            set_with = " · ".join(x for x in (key, env) if x)
            dotted = _config_key_for(env, key)
            return {"section": section, "label": label,
                    "value": "not set" if value is None else str(value),
                    "source": src(env), "means": means, "set_with": set_with,
                    "config_key": dotted, "env": env,
                    "choices": choices or _CHOICES.get(dotted or ""),
                    "secret": _is_secret_key(dotted)}

        # A budget cannot count a call on a model with no price. Say how
        # many there were today, where the budget settings are read.
        unpriced_today = 0
        with suppress(Exception):
            _today = await request.app.state.store.get_report_aggregates(_today_start_ts())
            unpriced_today = sum(int(r.get("unpriced_calls") or 0) for r in _today["daily"])
        unpriced_note = ""
        if unpriced_today:
            unpriced_note = (f" Today {unpriced_today} call{'s' if unpriced_today != 1 else ''} "
                             "on models with no price "
                             f"{'were' if unpriced_today != 1 else 'was'} not counted toward any "
                             "budget. Give the model a rate with AGENTICLEDGER_PRICING to count it.")

        try:
            from importlib.metadata import version as _v
            version = _v("agentic-ledger")
        except Exception:
            version = "unknown"
        if ".dev" in version:
            # An editable/source install stamps this at install time, so it
            # can name an old tag while the code is far newer — say so
            # instead of looking like a stale release.
            version += " (dev build, stamped when the package was installed; "\
                       "reinstall to refresh)"
        # Report the file this process actually loaded at startup, not what a
        # fresh search would find now — a file created after start has NOT
        # been read, and saying otherwise recreates the "I set the budget,
        # why is the wall still up?" trap. find_config is only the fallback
        # for embedded uses that never ran apply_config.
        cfg = loaded_path if load_attempted else find_config()
        rows = [
            row("Proxy", "version", version,
                means="Which build is running."),
            row("Proxy", "config file",
                str(cfg) if cfg else "none (using env vars and defaults)",
                means="The file this proxy read at startup, as a full path. "
                      "Searched in order: AGENTICLEDGER_CONFIG, "
                      "./agenticledger.toml, ~/.agenticledger/config.toml.",
                key="AGENTICLEDGER_CONFIG"),
            row("Proxy", "upstream",
                ("auto: anthropic calls → api.anthropic.com, openai-style → "
                 "api.openai.com") if upstream_auto else upstream_url,
                "AGENTICLEDGER_UPSTREAM_URL",
                means="Where your agents' calls are forwarded. Auto means no "
                      "upstream is configured, so each call goes to the "
                      "provider whose wire format it speaks.",
                key="[proxy] upstream_url"),
            row("Proxy", "upstream timeout", f"{upstream_timeout_text(upstream_timeout)} seconds",
                "AGENTICLEDGER_UPSTREAM_TIMEOUT",
                means="How long the ledger waits while a model server sends "
                      "nothing. A call that keeps sending data is never cut, "
                      "however long it runs. A call that stays silent longer "
                      "than this fails, and its record says so. Raise it for "
                      "models that think for a long time before answering. "
                      "From 1 to 86400 seconds. Managed gateway routes keep "
                      "their own limit of 60 seconds a call.",
                key="[proxy] upstream_timeout"),
            row("Proxy", "database", masked_dsn(dsn), "AGENTICLEDGER_DSN",
                means="Where the ledger is stored: a SQLite file or Postgres.",
                key="[proxy] db"),
            row("Proxy", "port", os.environ.get("AGENTICLEDGER_PORT", "8000"),
                "AGENTICLEDGER_PORT",
                means="The port the proxy and dashboard listen on.",
                key="[proxy] port"),
            # A program that embeds the app without saying where it listens
            # owns that choice, so the row is information only there.
            row("Proxy", "listening on",
                (f"{listen_host} (this machine only)" if _local_only
                 else f"{listen_host} (open to the network)") if listen_host
                else "set by the program that started this ledger",
                "AGENTICLEDGER_HOST",
                means="Which devices can reach the ledger. 127.0.0.1 is this "
                      "machine only. 0.0.0.0 opens it to your network, and "
                      "other devices then need the pairing key or the "
                      "dashboard key.",
                key="[proxy] host")
            | ({} if listen_host else {"config_key": None, "choices": None}),
            row("Access", "dashboard key", key_state(_auth_enabled),
                "AGENTICLEDGER_API_KEY",
                means="The key needed to read the ledger. Not set means open on "
                      "this machine only; visitors from other machines must "
                      "present the auto-generated pairing key (agenticledger "
                      "share prints the pairing link).",
                key="[keys] api_key / api_key_file"),
            row("Access", "sign-in",
                (f"{display_name(oidc_config)} ({oidc_config.issuer})"
                 if _oidc is not None else "off"),
                "AGENTICLEDGER_OIDC_ISSUER",
                means="Sign in with the company identity provider (OpenID Connect). "
                      "Groups map to roles; a person whose groups map to nothing is "
                      "refused. Keys keep working for scripts and agents.",
                key="[auth] oidc_issuer / oidc_client_id"),
            row("Access", "sign-in accounts", ", ".join(w.name for w in _ways.values()) or "off",
                "AGENTICLEDGER_GITHUB_CLIENT_ID" if "github" in _ways else "AGENTICLEDGER_GOOGLE_CLIENT_ID",
                means="People sign in with their own Google or GitHub account. An invite "
                      "from an administrator decides what each may do.",
                key="[auth] google_client_id / github_client_id"),
            row("Access", "invites", "on" if _invites else "off", "AGENTICLEDGER_INVITES",
                means="Whether an administrator can invite a person with a link that "
                      "works once. On by default where no company sign-in is set up.",
                key="[auth] invites"),
            row("Access", "group to role map",
                (", ".join(f"{g}={r}" for g, r in oidc_config.role_map.items()) or None)
                if _oidc is not None else None,
                "AGENTICLEDGER_OIDC_ROLE_MAP",
                means="Which identity-provider group grants which role; the highest "
                      "wins. '*' means any signed-in person.",
                key="[auth] oidc_role_map"),
            row("Access", "sign-in lifetime",
                (f"idle {oidc_config.idle_seconds / 3600:g}h, at most "
                 f"{oidc_config.max_seconds / 3600:g}h") if _oidc is not None else None,
                "AGENTICLEDGER_SESSION_IDLE_HOURS",
                means="A sign-in ends after this much idle time, and no later than "
                      "the absolute limit; an admin can end one sooner.",
                key="[auth] session_idle_hours / session_max_hours"),
            row("Access", "ingest key (relay)",
                key_state(bool(_ingest_key)) + ("" if _ingest_key else ": OPEN RELAY"),
                "AGENTICLEDGER_INGEST_KEY",
                means="The key agents must present to send calls through. Open "
                      "relay means anyone who can reach this port can spend your "
                      "provider credit. Team cards work here too.",
                key="[keys] ingest_key / ingest_key_file"),
            row("Access", "audit log",
                ("off" if not _audit_enabled else
                 "on, " + ("strict" if _audit_strict else "fail-open")
                 + (", keyed chain" if _audit_hmac_key else ", sha256 chain")
                 + (", stdout" if _audit_stdout else "")),
                "AGENTICLEDGER_AUDIT_LOG",
                means="Records who viewed, exported, deleted or changed what, plus "
                      "failed logins. Rows are hash-chained (keyed with HMAC when "
                      "AGENTICLEDGER_AUDIT_HMAC_KEY is set); strict refuses what "
                      "cannot be recorded; stdout and OTLP forward each row.",
                key="[audit] strict / hmac_key_file / stdout"),
            row("Budgets", "daily (whole ledger)", budget_daily,
                "AGENTICLEDGER_BUDGET_DAILY",
                means="Hard ceiling across everything, per UTC day. Enforced "
                      "before the call reaches the provider.",
                key="[budgets] daily"),
            row("Budgets", "per session", budget_session,
                "AGENTICLEDGER_BUDGET_SESSION",
                means="Ceiling for a single session: one chat, one story cycle.",
                key="[budgets] session"),
            row("Budgets", "per agent / day", budget_agent,
                "AGENTICLEDGER_BUDGET_AGENT",
                means="Ceiling per agent name, per UTC day.",
                key="[budgets] agent"),
            row("Budgets", "per user / day", budget_user,
                "AGENTICLEDGER_BUDGET_USER",
                means="Ceiling per user id, per UTC day.",
                key="[budgets] user"),
            row("Budgets", "on breach", f"{budget_action} → HTTP {budget_status}",
                "AGENTICLEDGER_BUDGET_ACTION",
                means="What happens at the wall: block the call or only warn, and "
                      "which answer the agent gets. 429 says 'come back later' "
                      "(with Retry-After), 402 says 'no' and stops retries.",
                key="[budgets] status"),
            row("Budgets", "unpriced models", _budget_unpriced,
                "AGENTICLEDGER_BUDGET_UNPRICED",
                means="A model with no price in the packs is recorded with cost "
                      "unknown, never $0, and cannot be counted. allow lets it "
                      "through uncounted (the log names the model); refuse turns "
                      "it away while any budget applies." + unpriced_note,
                key="[budgets] unpriced"),
            row("Capture", "stream usage", stream_usage,
                "AGENTICLEDGER_STREAM_USAGE",
                means="A streamed chat call reports its token counts only when asked. "
                      "On: when a client does not say either way, the ledger asks, "
                      "and keeps the extra usage event out of the client's stream. "
                      "A server that refuses the option fails the call. When its "
                      "answer names the option, the call's record says so: choose "
                      "Off, which applies to every server this ledger talks to. A "
                      "server that reports no counts for streamed calls leaves "
                      "tokens and cost empty. "
                      "Keep: the ledger asks and relays the stream untouched, usage "
                      "event included. Choose it when your upstream sends that event "
                      "whether asked or not and your clients read it. "
                      "Off: every request goes out exactly as sent.",
                key="[proxy] stream_usage"),
            row("Capture", "telemetry calls", "on" if telemetry_calls else "off",
                "AGENTICLEDGER_TELEMETRY_CALLS",
                means="Record Claude Code's own api_request telemetry (sent to "
                      "/v1/logs) as calls, for machines where the proxy cannot sit "
                      "in the request path. Metadata only: tokens, cost, latency, "
                      "no prompt. Leave off when the proxy is in the path, or every "
                      "call is counted twice.",
                key="[proxy] telemetry_calls"),
            row("Capture", "level", _capture_level, "AGENTICLEDGER_CAPTURE_LEVEL",
                means="full stores prompts and answers; metadata stores only the "
                      "numbers (tokens, cost, latency)."),
            row("Capture", "async capture", "on" if _async_capture else "off",
                "AGENTICLEDGER_ASYNC_CAPTURE",
                means="Write records in the background so capturing never adds "
                      "latency to your agent's call."),
            row("Capture", "redaction", "on" if redactor else "off",
                "AGENTICLEDGER_REDACT",
                means="Scrub emails, cards, and keys out of the STORED copy. What "
                      "your agent sends and receives is never modified."),
            row("Capture", "retention (days)", retention_days,
                "AGENTICLEDGER_RETENTION_DAYS",
                means="Delete captured calls older than this many days."),
            row("Bedrock", "direct capture",
                (f"signing as the ledger in {request.app.state.bedrock_signer.region}"
                 if getattr(request.app.state, "bedrock_signer", None) else "off"),
                "AWS_ACCESS_KEY_ID / AWS_PROFILE + AWS_REGION",
                means=("on: the ledger holds AWS credentials (standard chain) and re-signs "
                       "Bedrock calls itself. off: Bedrock calls are refused with the fix named. "
                       "The key itself is never shown or stored.")),
            row("Loops", "circuit breaker", _loop_action, "AGENTICLEDGER_LOOP_ACTION",
                means="warn flags a stuck loop in the dashboard; block actually "
                      "stops it before it burns more quota."),
            row("Loops", "completion promise", completion_promise or None,
                "AGENTICLEDGER_COMPLETION_PROMISE",
                means="The phrase your loop prints to declare victory. It turns "
                      "a run 'complete' instead of merely 'ended'.",
                key="[proxy] completion_promise"),
            row("Policy", "allowed models", ", ".join(_fleet_policy.allow_models) or None,
                "AGENTICLEDGER_ALLOW_MODELS",
                means="When set, only models matching these patterns pass; any "
                      "other model is refused with the rule named. Team cards can "
                      "narrow this list, never widen it.",
                key="[policy] allow_models"),
            row("Policy", "denied models", ", ".join(_fleet_policy.deny_models) or None,
                "AGENTICLEDGER_DENY_MODELS",
                means="Models matching these patterns are refused, whatever else "
                      "allows them. Deny always wins.",
                key="[policy] deny_models"),
            row("Policy", "allowed providers", ", ".join(_fleet_policy.allow_providers) or None,
                "AGENTICLEDGER_ALLOW_PROVIDERS",
                means="When set, only these providers pass (openai, anthropic, "
                      "bedrock, azure-openai). Patterns allowed.",
                key="[policy] allow_providers"),
            row("Policy", "denied providers", ", ".join(_fleet_policy.deny_providers) or None,
                "AGENTICLEDGER_DENY_PROVIDERS",
                means="Providers refused outright, whatever the model.",
                key="[policy] deny_providers"),
            row("Replay", "same-provider replay",
                "on" if replay_api_key else "off", "AGENTICLEDGER_REPLAY_API_KEY",
                means="Key for re-running a captured call on its own provider. The "
                      "proxy never stores your agents' credentials, so replay needs "
                      "its own.",
                key="[replay] api_key / api_key_file"),
        ]
        for prov, tcfg in (replay_targets or {}).items():
            host = urlparse(tcfg["url"]).netloc or tcfg["url"]
            local = host.split(":")[0] in ("localhost", "127.0.0.1")
            rows.append(row("Replay", f"target: {prov}",
                            f"{host}{' (local, free)' if local else ''}",
                            f"AGENTICLEDGER_REPLAY_{prov.upper()}_URL",
                            means=("A local destination. Replays here cost nothing."
                                   if local else
                                   f"Replays sent here run on {prov} and cost real tokens."),
                            key=f"[replay] {prov}_url + {prov}_key"))
        rows.append(row("Alerts", "webhook",
                        key_state(bool(_alert_config and _alert_config.webhook_url)),
                        "AGENTICLEDGER_ALERT_WEBHOOK_URL",
                        means="Where alerts are posted: Slack, Discord, PagerDuty. "
                              "Alerts notify after the fact; budgets block before."))
        rows.append(row("Alerts", "format",
                        _notifier.format if _notifier.enabled else None,
                        "AGENTICLEDGER_ALERT_FORMAT",
                        means="The shape of each notification: Slack, Discord and "
                              "PagerDuty are recognised from the URL; anything else "
                              "gets plain JSON. Set this to override.",
                        key="[alerts] format"))
        rows.append(row("Alerts", "PagerDuty key",
                        key_state(bool(_notifier.config.pagerduty_key)),
                        "AGENTICLEDGER_ALERT_PAGERDUTY_KEY",
                        means="The Events v2 integration key; needed only when the "
                              "webhook is events.pagerduty.com.",
                        key="[alerts] pagerduty_key / pagerduty_key_file"))
        rows.append(row("Alerts", "public URL", _notifier.config.public_url,
                        "AGENTICLEDGER_PUBLIC_URL",
                        means="Where this dashboard is reachable, so every "
                              "notification about a run or session links straight "
                              "to it.",
                        key="[alerts] public_url"))
        rows.append(row("Alerts", "daily digest (UTC hour)", digest_hour,
                        "AGENTICLEDGER_DIGEST_HOUR",
                        means="Hour of day to post a last-24h spend summary to the "
                              "webhook above."))
        from ..config import loaded_path as _loaded
        return JSONResponse({"rows": rows,
                             "config_path": str(_config_target()),
                             "config_loaded": _loaded is not None,
                             "restart_required": bool(getattr(app.state, "config_dirty", False))})

    @app.get("/api/calls/{action_id}")
    async def api_get_call(action_id: str, request: Request) -> JSONResponse:
        """One call by id — lets the dashboard follow a replay's
        parent_action_id back to the original call's session."""
        principal = await _require(request, ROLE_VIEWER)
        row = await request.app.state.store.get(action_id)
        if row is None or not (await _scope_for(request, principal)).allows_row(row):
            raise HTTPException(status_code=404, detail="action_id not found")
        return JSONResponse(row)

    @app.get("/api/replay/targets")
    async def api_replay_targets(request: Request) -> JSONResponse:
        """Where replays can go — feeds the dashboard's destination dropdown
        with real places instead of wire-format names."""
        await _require(request, ROLE_VIEWER)
        out = []
        for prov, cfg in (replay_targets or {}).items():
            host = urlparse(cfg["url"]).netloc or cfg["url"]
            out.append({"provider": prov, "host": host,
                        "local": host.split(":")[0] in ("localhost", "127.0.0.1")})
        return JSONResponse({"targets": out, "same_provider": bool(replay_api_key)})

    @app.get("/api/replay/models")
    async def api_replay_models(request: Request, provider: str = "") -> JSONResponse:
        """Ask a replay target what models it serves (GET /v1/models), so the
        dashboard can offer the names actually loaded in e.g. LM Studio."""
        await _require(request, ROLE_VIEWER)
        target = (replay_targets or {}).get(provider)
        if not target:
            raise HTTPException(status_code=404, detail=f"no replay target for {provider!r}")
        client = request.app.state.replay_clients[provider]
        try:
            resp = await client.get(
                "/v1/models", headers=replay_auth_headers(provider, target["key"]))
            data = resp.json()
        except Exception:
            return JSONResponse({"models": []})
        models = [m.get("id") for m in (data.get("data") or [])
                  if isinstance(m, dict) and m.get("id")]
        return JSONResponse({"models": models})

    class _ReplayError(Exception):
        """A replay attempt that failed for a describable reason."""
        def __init__(self, status: int, payload: dict):
            self.status, self.payload = status, payload
            super().__init__(payload.get("error"))

    def _resolve_replay_provider(original: dict, model: str, explicit: str) -> str:
        source_provider = original.get("provider")
        provider = explicit.strip() or infer_provider(model)
        if not provider:
            # Unrecognized model name — usually a local one. If the capture's
            # own provider has no way to replay but exactly one target is
            # configured, that target is obviously where this goes.
            targets = replay_targets or {}
            source_can_replay = source_provider in targets or bool(replay_api_key)
            if not source_can_replay and len(targets) == 1:
                provider = next(iter(targets))
            else:
                provider = source_provider
        return provider

    async def _replay_once(app_ref, original: dict, model: str, provider: str,
                           replay_session_id: str, stop_generation: int, *, batch=None) -> dict:
        """Re-execute one captured call and store the result. Raises
        _ReplayError with an HTTP-shaped payload on any describable failure —
        the single-call endpoint maps it to a response, the batch job files
        it as a failed step."""
        source_provider = original.get("provider")
        try:
            if provider == source_provider:
                path, body = build_replay_request(original, model)
            else:
                path, body = build_cross_request(original, model, provider)
        except NotTranslatable as exc:
            raise _ReplayError(400, {"error": f"Not replayable on {provider}: {exc}"}) from None

        target = (replay_targets or {}).get(provider)
        if target:
            client, key = app_ref.state.replay_clients[provider], target["key"]
        elif provider == source_provider and replay_api_key:
            client, key = app_ref.state.client, replay_api_key
        else:
            raise _ReplayError(409, {
                "error": f"No replay target for {provider!r} — pick a provider in "
                         "the replay panel's dropdown, or set "
                         f"AGENTICLEDGER_REPLAY_{provider.upper()}_KEY (and _URL for a "
                         "local server like LM Studio, where any key works)."})

        # A queued batch may have lost its source while an earlier step ran.
        if await app_ref.state.store.get(original["action_id"]) is None:
            raise _ReplayError(404, {"error": "Original call was removed."})
        if batch and batch["cancel_requested"]:
            raise _ReplayError(409, {"error": "Batch cancelled."})
        if app_ref.state.calls_stopped or stop_generation != app_ref.state.stop_generation:
            raise _ReplayError(409, {"error": STOPPED_REPLAY})
        start = time.time()
        try:
            upstream = await client.post(
                "/" + path, json=body,
                headers=replay_auth_headers(provider, key),
            )
        except Exception as exc:
            where = target["url"] if target else str(client.base_url)
            local = any(h in where for h in ("localhost", "127.0.0.1"))
            hint = (" Is the local server running? (LM Studio: Developer tab → "
                    "Start Server.)") if local else ""
            raise _ReplayError(502, {
                "error": f"Couldn't reach the {provider} replay target at {where} "
                         f"({exc}).{hint}"}) from None
        latency_ms = (time.time() - start) * 1000
        if upstream.status_code != 200:
            payload = {"error": "Upstream rejected the replay",
                       "upstream_status": upstream.status_code,
                       "detail": upstream.text[:500]}
            if upstream.status_code == 401:
                payload["hint"] = (
                    "The replay key was rejected by the provider — check "
                    "AGENTICLEDGER_REPLAY_API_KEY. A Claude Code subscription "
                    "login is not an API key; create one at console.anthropic.com, "
                    "or replay for free against a local model (see the LM Studio "
                    "integration guide)."
                )
            raise _ReplayError(502, payload)
        resp = normalize_response(upstream.json(), latency_ms, model)
        # The stored replay record carries what was ACTUALLY sent — for a
        # cross-provider replay that is the translated conversation.
        sent_system = body.get("system")
        req = CanonicalRequest(
            messages=body.get("messages") or [], model_id=model,
            provider=provider or "", timestamp=start,
            tools=original.get("tools"),
            system_prompt=(sent_system if isinstance(sent_system, str) and sent_system
                           else content_text(sent_system)
                           or system_text(body.get("messages"))
                           or system_text(body.get("input")) or None),
            temperature=original.get("temperature"), max_tokens=original.get("max_tokens"),
        )
        new_id = str(uuid.uuid4())
        apply_capture_policy(req, resp, _capture_level, _redactor)
        async with _erasure_lock:
            if await app_ref.state.store.get(original["action_id"]) is None:
                raise _ReplayError(404, {"error": "Original call was removed."})
            await app_ref.state.store.save(
                new_id, req, resp,
                session_id=replay_session_id,
                agent_name=original.get("agent_name"),
                user_id=original.get("user_id"),
                person_id=original.get("person_id"),
                user_label=original.get("user_label"),
                framework="replay",
                parent_action_id=original["action_id"],
                environment=original.get("environment") or "development",
            )
        return {
            "action_id": new_id, "model_id": model, "provider": provider,
            "content": resp.content, "tool_calls": resp.tool_calls,
            "tokens_in": resp.tokens_in, "tokens_out": resp.tokens_out,
            "cache_read_tokens": resp.cache_read_tokens,
            "cache_write_tokens": resp.cache_write_tokens,
            "cost_usd": resp.cost_usd, "latency_ms": round(latency_ms, 1),
        }

    _REPLAY_UNCONFIGURED = (
        "Replay is not configured — set AGENTICLEDGER_REPLAY_API_KEY "
        "(same-provider) or AGENTICLEDGER_REPLAY_OPENAI_KEY / "
        "AGENTICLEDGER_REPLAY_ANTHROPIC_KEY (any provider, including "
        "a local LM Studio URL) on the proxy.")

    @app.post("/api/replay")
    async def api_replay(request: Request) -> JSONResponse:
        """Re-execute a captured call using the proxy's replay credentials —
        on the original provider, or translated to the other provider's wire
        format (cross-provider replay); the result is stored as a new call
        linked to the original."""
        principal = await _require(request, ROLE_EDITOR)
        if not replay_api_key and not (replay_targets or {}):
            return JSONResponse({"error": _REPLAY_UNCONFIGURED}, status_code=409)
        stop_generation = request.app.state.stop_generation
        if request.app.state.calls_stopped:
            # A replay spends real tokens: it is a call like any other.
            await _audit(principal, request, "replay_refused", None,
                         "stop all calls is engaged")
            return JSONResponse(
                {"error": "Replay refused: " + _stop_message(request.app.state.calls_stopped)},
                status_code=409)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        action_id = str(payload.get("action_id") or "").strip()
        original = await request.app.state.store.get(action_id) if action_id else None
        if original is not None and not (await _scope_for(request, principal)).allows_row(original):
            original = None
        if original is None:
            raise HTTPException(status_code=404, detail="action_id not found")
        reason = replayable_reason(original)
        if reason:
            return JSONResponse({"error": f"Not replayable: {reason}"}, status_code=400)

        model = str(payload.get("model") or original["model_id"]).strip()
        provider = _resolve_replay_provider(
            original, model, str(payload.get("provider") or ""))
        try:
            replay = await _replay_once(request.app, original, model, provider,
                                        f"replay-{action_id[:8]}", stop_generation)
        except _ReplayError as exc:
            return JSONResponse(exc.payload, status_code=exc.status)
        await _audit(principal, request, "replay", action_id, f"model={model}")
        return JSONResponse({
            "original": {
                "action_id": action_id, "model_id": original["model_id"],
                "content": original.get("content"),
                "tokens_in": original.get("tokens_in"), "tokens_out": original.get("tokens_out"),
                "cache_read_tokens": original.get("cache_read_tokens"),
                "cache_write_tokens": original.get("cache_write_tokens"),
                "cost_usd": original.get("cost_usd"), "latency_ms": original.get("latency_ms"),
            },
            "replay": replay,
        })

    async def _batch_steps(request, principal, run_id, session_id):
        store = request.app.state.store
        calls = (await store.get_run_calls(run_id) if run_id
                 else await store.get_session(session_id))
        visible = await _scope_for(request, principal)
        if not visible.allows_calls(calls) or (run_id and not await visible.allows_group(store, "run", run_id)):
            calls = []

        return [c for c in calls if c.get("framework") != "replay"]

    def _replay_selection(steps):
        # Live traces can grow between the estimate and a user's click.
        ids = [step["action_id"] for step in steps if replayable_reason(step) is None]
        return hashlib.sha256(json.dumps(ids).encode()).hexdigest()

    dataset_checks, read_dataset, visible_datasets = install_datasets(
        app, _require, _scope_for, _audit, _redactor, _capture_level)

    async def _dataset_plan(request, principal, dataset_id, version, model, provider):
        if not isinstance(dataset_id, str) or not dataset_id.strip() or type(version) is not int or version < 1:
            raise HTTPException(400, "Choose a dataset and a specific version.")
        state = request.app.state
        data = await read_dataset(request, dataset_id, version)
        steps, info = await bulk_replay.plan_dataset(
            state.store, data, model, provider, _resolve_replay_provider, replay_targets or {}, replay_api_key)
        if not role_satisfies(principal.role, ROLE_EDITOR):
            info["blocked"] = "An editor can run a dataset replay. You can view saved results."
        elif state.calls_stopped:
            info["blocked"] = "Calls are stopped on this proxy."
        elif _capture_level != "full":
            info["blocked"] = "Dataset replay requires full capture for evaluation."
        elif not (replay_api_key or replay_targets):
            info["blocked"] = "Configure a replay destination on the proxy to run a dataset replay."
        return steps, info

    @app.get("/api/replay/preview")
    async def api_replay_preview(request: Request, run_id: str = "", session_id: str = "",
                                 model: str = "", provider: str = "", dataset_id: str = "",
                                 version: Optional[int] = None) -> JSONResponse:
        """Local preflight. Apply the same visibility and eligibility rules as dispatch."""
        principal = await _require(request, ROLE_VIEWER)
        run_id, session_id, model = run_id.strip(), session_id.strip(), model.strip()
        if dataset_id or version is not None:
            if run_id or session_id:
                raise HTTPException(400, "Choose only one dataset, trace or run.")
            state = request.app.state
            steps, info = await _dataset_plan(request, principal, dataset_id, version, model, provider)
            if model and not info["blocked"]:
                key = bulk_replay.review_key(principal, info, model, steps, state.stop_generation)
                info["selection"] = state.dataset_reviews.issue(key)
            return JSONResponse(info, headers={"Cache-Control": "no-store"})
        if bool(run_id) == bool(session_id):
            raise HTTPException(400, "Choose one trace or run.")
        steps = await _batch_steps(request, principal, run_id, session_id)
        eligible, reasons = [], {}
        for step in steps:
            reason = replayable_reason(step)
            if reason:
                reasons[reason] = reasons.get(reason, 0) + 1
            else:
                eligible.append(step)
        target = None
        estimate = None
        blocked = None
        if not eligible:
            blocked = ("No original model calls are available here. Events and replay copies "
                       "cannot start another comparison." if not steps else "No replayable inputs.")
        elif model:
            target = _resolve_replay_provider(eligible[0], model, provider)
            estimate = estimate_whatif(eligible, model, target)
            if target not in (replay_targets or {}) and not (
                    replay_api_key and all(row["provider"] == target for row in eligible)):
                blocked = "This destination is unavailable. Configure replay on the proxy or pick another model."
            else:
                for row in eligible:
                    if row["provider"] != target:
                        try:
                            build_cross_request(row, model, target)
                        except NotTranslatable:
                            blocked = "Some inputs cannot be converted for this destination. Choose the original provider."
                            break
        if eligible:
            if not role_satisfies(principal.role, ROLE_EDITOR):
                blocked = "An editor can start a replay. You can still view saved comparisons and estimate costs."
            elif request.app.state.calls_stopped:
                blocked = "Calls are stopped on this proxy."
            elif not (replay_api_key or replay_targets):
                blocked = ("To run comparisons, configure a replay destination on the proxy "
                           "(AGENTICLEDGER_REPLAY_OPENAI_KEY or AGENTICLEDGER_REPLAY_ANTHROPIC_KEY) and restart it.")
        return JSONResponse({
            "eligible": len(eligible), "total": len(steps), "skipped": reasons,
            "provider": target, "blocked": blocked,
            "selection": _replay_selection(steps) if model else None,
            "estimated_cost_usd": (estimate["estimated_cost_usd"]
                                   if estimate and estimate["calls"] == len(eligible) else None),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/replay/batch")
    async def api_replay_batch(request: Request) -> JSONResponse:
        """Replay a run, session or verified dataset version on a single model."""
        principal = await _require(request, ROLE_EDITOR)
        if not replay_api_key and not (replay_targets or {}):
            return JSONResponse({"error": _REPLAY_UNCONFIGURED}, status_code=409)
        stop_generation = request.app.state.stop_generation
        if request.app.state.calls_stopped:
            # A replay spends real tokens: it is a call like any other.
            await _audit(principal, request, "replay_refused", None,
                         "stop all calls is engaged")
            return JSONResponse(
                {"error": "Replay refused: " + _stop_message(request.app.state.calls_stopped)},
                status_code=409)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(payload, dict):
            raise HTTPException(400, "Expected a replay request.")
        run_id = str(payload.get("run_id") or "").strip()
        session_id = str(payload.get("session_id") or "").strip()
        dataset_id, version = payload.get("dataset_id"), payload.get("version")
        dataset = "dataset_id" in payload or "version" in payload
        if sum((bool(run_id), bool(session_id), dataset)) != 1:
            raise HTTPException(400, "Choose only one dataset, trace or run.")
        model = str(payload.get("model") or "").strip()
        if not model:
            return JSONResponse({"error": "model is required"}, status_code=400)
        requested = str(payload.get("provider") or "")
        if dataset:
            steps, info = await _dataset_plan(request, principal, dataset_id, version, model, requested)
            if info["blocked"]:
                raise HTTPException(409, info["blocked"])
            key = bulk_replay.review_key(principal, info, model, steps, stop_generation)
            request.app.state.dataset_reviews.consume(payload.get("selection"), key)
            provider = info["provider"]
        else:
            steps = await _batch_steps(request, principal, run_id, session_id)
            if not steps:
                raise HTTPException(status_code=404, detail="no calls found for that scope")
            if "selection" in payload and payload["selection"] != _replay_selection(steps):
                return JSONResponse({"error": "The calls changed. Review the updated cost before replaying."},
                                    status_code=409)
            source = next((step for step in steps if replayable_reason(step) is None), steps[0])
            provider = _resolve_replay_provider(source, model, requested)

        ref = dataset_id or run_id or session_id
        scope = "dataset" if dataset else "run" if run_id else "session"
        job = _new_batch(scope, ref, version, model, provider, steps)
        await _start_batches(request, principal, [job], steps, stop_generation)
        return JSONResponse({k: job[k] for k in ("job_id", "total", "provider", "replay_session_id")},
                            status_code=202)

    @app.post("/api/replay/compare/preview")
    async def api_compare_preview(request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_EDITOR)
        state = request.app.state
        data = await comparisons.payload(request, "candidates")
        _, review, key = await comparisons.plan(
            request, principal, data, state.stop_generation, _dataset_plan)
        review["selection"] = state.dataset_reviews.issue(key)
        return JSONResponse(review, headers={"Cache-Control": "no-store"})

    @app.post("/api/replay/compare")
    async def api_compare_models(request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_EDITOR)
        state = request.app.state
        generation = state.stop_generation
        data = await comparisons.payload(request, "candidates")
        steps, review, key = await comparisons.plan(request, principal, data, generation, _dataset_plan)
        state.dataset_reviews.consume(data.get("selection"), key)
        comparison_id = str(uuid.uuid4())
        jobs = [_new_batch("dataset", review["dataset_id"], review["version"], c["model"], c["provider"],
                           steps, comparison_id) for c in review["candidates"]]
        await _start_batches(request, principal, jobs, steps, generation)
        return JSONResponse({"comparison_id": comparison_id, "jobs": jobs}, status_code=202)

    def _new_batch(scope, ref, version, model, provider, steps, comparison_id=None):
        job_id = str(uuid.uuid4())
        job = {
            "job_id": job_id, "scope": scope, "ref_id": ref, "dataset_version": version,
            "comparison_id": comparison_id,
            "model": model, "provider": provider,
            "replay_session_id": f"replay-{scope if scope != 'session' else 'sess'}-{job_id}",
            "started_at": time.time(),
            "total": len(steps), "done": 0, "status": "running",
            "steps": [], "error": None,
        }
        if scope == "dataset":
            job.update(cancel_requested=False, initial_total=len(steps))
        return job

    async def _start_batches(request, principal, jobs, steps, generation):
        state = request.app.state
        for job in jobs:
            await _audit(principal, request, "replay_batch", job["ref_id"],
                         f"model={job['model']} steps={len(steps)} provider={job['provider']} "
                         f"version={job['dataset_version']} comparison={job['comparison_id']}")
        async with _erasure_lock:
            if (jobs[0]["scope"] == "dataset"
                    and len(await state.store.dataset_inputs([s["action_id"] for s in steps])) != len(steps)):
                raise HTTPException(409, "The dataset changed. Review the updated cost.")
            if state.calls_stopped or generation != state.stop_generation:
                raise HTTPException(409, STOPPED_REPLAY)
            # Persist the entire selection before any candidate can contact a provider.
            await state.store.start_replays(jobs, steps)
        for job in jobs:
            _launch_batch(request, principal, job, steps, generation)

    def _launch_batch(request, principal, job, steps, stop_generation):
        app_ref = request.app
        store = app_ref.state.store
        job_id, model, provider = job["job_id"], job["model"], job["provider"]
        dataset = job["scope"] == "dataset"
        dataset_id, version = job["ref_id"], job["dataset_version"]
        app_ref.state.replay_jobs[job_id] = job

        async def _load_case(action_id):
            if not await store.dataset_replayable(dataset_id, version, action_id):
                return None
            original = await store.get(action_id)
            if original is None or not (await _scope_for(request, principal)).allows_row(original):
                return None
            return original

        async def _send_case(original):
            return await _replay_once(app_ref, original, model, provider, job["replay_session_id"],
                                      stop_generation, batch=job)

        async def _run_job() -> None:
            if dataset:
                await bulk_replay.run_dataset(
                    app_ref.state, job, steps, stop_generation, _load_case, _send_case)
                return
            for position, original in enumerate(steps):
                reason = replayable_reason(original)
                if app_ref.state.calls_stopped or stop_generation != app_ref.state.stop_generation:
                    step = replay_step(original, status="cancelled", reason=STOPPED_REPLAY)
                elif reason:
                    step = replay_step(original, status="skipped", reason=reason)
                else:
                    try:
                        replay = await _replay_once(
                            app_ref, original, model, provider, job["replay_session_id"],
                            stop_generation)
                        step = replay_step(original, replay)
                    except _ReplayError as exc:
                        step = replay_step(original, status="failed", reason=exc.payload.get("error"))
                    except Exception as exc:
                        step = replay_step(original, status="failed", reason=str(exc))
                try:
                    await store.record_replay(job_id, position, step)
                except Exception:
                    logger.exception("Could not persist replay outcome for %s", job_id)
                    job["error"] = "Some replay outcomes could not be saved."
                job["steps"].append(step)
                job["done"] += 1
            finish_replay(job)

        # Keep progress in memory only while running. Reopen completed
        # reports from the retained rows so deletion and repricing take
        # effect without keeping stale response snippets in the process.
        def _finished(task):
            app_ref.state.replay_tasks.discard(task)
            app_ref.state.replay_jobs.pop(job_id, None)
            if not task.cancelled() and task.exception():
                logger.error("Replay task exited early", exc_info=task.exception())

        task = asyncio.create_task(_run_job())
        app_ref.state.replay_tasks.add(task)
        task.add_done_callback(_finished)

    async def _visible_replay(store, visible, job, datasets=None):
        # Unfiled generated copies inherit access through their source.
        # A later explicit filing on the copy can narrow that access.
        assigned = visible.project_of({"session_id": job["replay_session_id"]})
        if assigned and not visible.allows_project(assigned):
            return False
        if job["scope"] == "dataset":
            if datasets is None:
                datasets = {}
            ref = job["ref_id"]
            if ref not in datasets:
                try:
                    versions = await visible_datasets(store, visible, ref)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                    versions = []
                datasets[ref] = {v["version"] for v in versions}
            return job["dataset_version"] in datasets[ref]
        return await visible.allows_group(store, job["scope"], job["ref_id"])

    def _cached_replay(state, row):
        job = state.replay_jobs.get(row["job_id"])
        # Cascading erasure can remove steps while the process is running.
        if job and job["scope"] == "dataset" and job["total"] != row["total"]:
            # Hide removed action IDs without prematurely marking a live job done.
            return dict(job, steps=[])
        if job and job["total"] == row["total"]:
            return job
        return None

    @app.get("/api/replay/jobs")
    async def api_replay_jobs(request: Request, scope: str = "",
                              ref_id: str = "",
                              replay_session_id: str = "", version: Optional[int] = None) -> JSONResponse:
        """Find every retained batch, including older retries on other models."""
        principal = await _require(request, ROLE_VIEWER)
        visible = await _scope_for(request, principal)
        state = request.app.state
        if version is not None and (scope != "dataset" or not 1 <= version <= 2147483647):
            raise HTTPException(400, "A version filter requires a dataset and a positive version number.")
        rows = await state.store.list_replays(
            scope=scope, ref_id=ref_id, replay_session_id=replay_session_id, dataset_version=version)
        jobs, datasets = [], {}
        for row in rows:
            if await _visible_replay(state.store, visible, row, datasets):
                jobs.append(_cached_replay(state, row) or
                            dict(row, rebuilt=True, done=row["total"], status="done"))
        if not rows:
            candidate = replay_session_id
            if not candidate and scope in ("run", "session") and ref_id:
                candidate = f"replay-{'run' if scope == 'run' else 'sess'}-{ref_id[:8]}"
            if candidate:
                card = await legacy_replay(state.store, candidate)
                if (card and (not ref_id or card["ref_id"] == ref_id)
                        and (not scope or card["scope"] == scope)
                        and await _visible_replay(state.store, visible, card)):
                    jobs.append(card)
        return JSONResponse({"jobs": [
            {**{k: j[k] for k in ("job_id", "scope", "ref_id", "model", "provider",
                                  "status", "done", "total", "replay_session_id")},
             "dataset_version": j.get("dataset_version"), "comparison_id": j.get("comparison_id"),
             "rebuilt": bool(j.get("rebuilt"))}
            for j in jobs]})

    async def _read_replay(job_id: str, request: Request, *, pairs=None, score_dataset=False,
                           progress_only=False):
        principal = await _require(request, ROLE_VIEWER)
        visible = await _scope_for(request, principal)
        state = request.app.state
        if job_id.startswith("db:"):
            job = await legacy_replay(state.store, job_id[3:], pairs=pairs)
            if job and await _visible_replay(state.store, visible, job):
                return job
        else:
            rows = await state.store.list_replays(job_id=job_id)
            if rows and await _visible_replay(state.store, visible, rows[0]):
                job = _cached_replay(state, rows[0])
                if progress_only:
                    return job or dict(rows[0], done=rows[0]["total"], status="waiting")
                if job and pairs is not None and job["status"] == "running":
                    raise HTTPException(status_code=409, detail="Wait for this replay to finish.")
                auto = score_dataset and rows[0]["scope"] == "dataset" and not job
                if auto:
                    pairs = {}
                if not job or pairs is not None:
                    job = await rebuild_replay(state.store, rows[0], pairs=pairs)
                if job and auto:
                    pin = {"dataset_id": job["ref_id"], "version": job["dataset_version"]}
                    try:
                        checks, metadata = await dataset_checks(request, pin, pairs)
                        job["evaluation"] = dict(evaluate_replay(
                            pairs, job["initial_total"] or job["total"], checks,
                            known_size=job["initial_total"] is not None), dataset=metadata)
                    except ValueError as exc:
                        job["evaluation_error"] = str(exc)
                if job:
                    return job
        raise HTTPException(status_code=404, detail="job not found")

    reviews.install_reviews(app, _require, _audit, _read_replay, replay_targets or {},
                            _fleet_policy, _redactor, _capture_level)

    @app.get("/api/replay/opportunities")
    async def api_opportunities(request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_VIEWER)
        scope = await _scope_for(request, principal)
        state = request.app.state
        headers = await visible_datasets(state.store, scope)
        versions = {h["dataset_id"]: {h["version"]} for h in headers}
        latest = {key: {} for key in versions}
        if versions:
            # list_replays is oldest first. Keep the last visible attempt even if it failed.
            for job in await state.store.list_replays(scope="dataset"):
                if job["ref_id"] in versions and await _visible_replay(state.store, scope, job, versions):
                    latest[job["ref_id"]][job["provider"], job["model"]] = job
        rows = await optimization.opportunities(state.store, headers, latest, state.replay_jobs)
        await _audit(principal, request, "cost_opportunities", "", f"datasets={len(rows)}")
        return JSONResponse({"datasets": rows}, headers={"Cache-Control": "no-store"})

    @app.post("/api/replay/regression")
    async def api_regression(request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_VIEWER)
        report = await regression.check(request, await dataset_payload(request), read_dataset, _read_replay)
        await _audit(principal, request, "regression_check", report["dataset_id"],
                     f"version={report['version']} status={report['status']} cases={report['evaluated']}")
        return JSONResponse(report, headers={"Cache-Control": "no-store"})

    @app.post("/api/replay/compare/results")
    async def api_compare_results(request: Request) -> JSONResponse:
        """Read selected jobs against their pinned checks without re-dispatching any calls."""
        await _require(request, ROLE_VIEWER)
        data = await comparisons.payload(request, "job_ids")
        ids = data["job_ids"]
        if (not all(comparisons.valid_text(i) and i and not i.startswith("db:") for i in ids)
                or len(set(ids)) != len(ids)):
            raise HTTPException(400, "Select distinct dataset replays.")
        # Avoid rebuilding thousands of completed steps every poll while a slower
        # candidate is still running. Score all candidates together on the final read.
        progress = any(i in request.app.state.replay_jobs for i in ids)
        rows = []
        for job_id in ids:
            job = await _read_replay(job_id, request, score_dataset=True, progress_only=progress)
            if (job["scope"] != "dataset" or job["ref_id"] != data.get("dataset_id")
                    or type(data.get("version")) is not int or job["dataset_version"] != data["version"]):
                raise HTTPException(400, "Select replays of the same dataset version.")
            rows.append(comparisons.summarize(job))
        return JSONResponse(comparisons.results(rows), headers={"Cache-Control": "no-store"})

    @app.get("/api/replay/jobs/{job_id}")
    async def api_replay_job(job_id: str, request: Request) -> JSONResponse:
        return JSONResponse(await _read_replay(job_id, request, score_dataset=True),
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/replay/jobs/{job_id}/cancel")
    async def api_cancel_dataset_replay(job_id: str, request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_EDITOR)
        state = request.app.state
        job = state.replay_jobs.get(job_id)
        if not job or job["scope"] != "dataset" or not await _visible_replay(
                state.store, await _scope_for(request, principal), job):
            raise HTTPException(404, "Active dataset replay not found.")
        await _audit(principal, request, "dataset_replay_cancel", job_id)
        job["cancel_requested"] = True
        return JSONResponse({"cancel_requested": True})

    @app.post("/api/replay/jobs/{job_id}/evaluate")
    async def api_replay_evaluate(job_id: str, request: Request) -> JSONResponse:
        """Evaluate the stored pair, including text beyond the preview.
        No provider dispatch, tool execution or storage of check contents."""
        pairs = {}
        job = await _read_replay(job_id, request, pairs=pairs)
        try:
            payload = await request.json()
            dataset = None
            if job["scope"] == "dataset" and payload != {
                    "dataset_id": job["ref_id"], "version": job["dataset_version"]}:
                raise ValueError("Use this replay's pinned dataset version.")
            if isinstance(payload, dict) and "dataset_id" in payload:
                payload, dataset = await dataset_checks(request, payload, pairs)
            result = evaluate_replay(
                pairs, job.get("initial_total") or job["total"], payload,
                known_size=job.get("initial_total") is not None)
            if dataset:
                result["dataset"] = dataset
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            raise HTTPException(status_code=400, detail="Invalid evaluation JSON.") from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/whatif")
    async def api_whatif(request: Request, model: str,
                         session_id: str = "", run_id: str = "",
                         action_id: str = "") -> JSONResponse:
        """Reprice captured token counts against another model — pure math,
        zero API calls: 'this run on haiku would have cost $0.31'."""
        principal = await _require(request, ROLE_VIEWER)
        scopes = [("session_id", session_id), ("run_id", run_id), ("action_id", action_id)]
        chosen = [(f, v) for f, v in scopes if v.strip()]
        if len(chosen) != 1:
            return JSONResponse(
                {"error": "pass exactly one of session_id, run_id, action_id"},
                status_code=400,
            )
        field, value = chosen[0]
        rows = await request.app.state.store.get_token_rows(field, value.strip())
        visible = await _scope_for(request, principal)
        if rows and not visible.unscoped:
            # The token rows are slim (model and counts); place the target
            # itself, whichever kind it is.
            store = request.app.state.store
            if field == "action_id":
                head = await store.get(value.strip())
                allowed = head is not None and visible.allows_row(head)
            else:
                allowed = await visible.allows_group(store, field.removesuffix("_id"), value.strip())
            if not allowed:
                rows = []
        if not rows:
            raise HTTPException(status_code=404, detail=f"no calls for {field}={value}")
        result = estimate_whatif(rows, model.strip(), infer_provider(model))
        if result is None:
            return JSONResponse(
                {"error": f"no pricing known for {model!r} — add it via "
                          "AGENTICLEDGER_PRICING or use a model from the built-in table"},
                status_code=400,
            )
        return JSONResponse(result)

    @app.get("/api/reports")
    async def api_reports(request: Request, days: int = 30,
                          tz_offset_minutes: int = 0,
                          project: str = "") -> JSONResponse:
        """Spend insights over the window: daily trend, model mix with
        signed cache savings, and per-agent totals. tz_offset_minutes shifts
        the day bucketing (positive = east of UTC) so 'per day' can mean the
        viewer's local day; budgets and the digest remain UTC. `project`
        scopes every number to one project (or "run:<id>" for a run-default
        group), resolved the same way the sidebar files sessions (#107)."""
        principal = await _require(request, ROLE_VIEWER)
        await _audit(principal, request, "view_reports",
                     details=f"days={days} project={project or '-'}")
        days = max(1, min(days, 365))
        tz_offset_minutes = max(-840, min(tz_offset_minutes, 840))
        _since = time.time() - days * 86400
        store = request.app.state.store
        scope_ids, projects = await _project_session_scope(store, principal, _since, project)
        raw = await store.get_report_aggregates(
            _since, tz_offset_minutes=tz_offset_minutes,
            session_ids=scope_ids)
        teams = raw.get("teams") or []
        if teams:
            # Answer "who ran dry?" at a glance: pair each team's row with its
            # card's daily allowance and what it has spent TODAY (budgets are
            # daily-UTC, independent of the report window).
            budgets = await store.get_team_budgets()
            budgeted = [row["team"] for row in teams if row["team"] in budgets]
            if budgeted:
                day_start = (datetime.datetime.now(datetime.timezone.utc)
                             .replace(hour=0, minute=0, second=0, microsecond=0)
                             .timestamp())
                spending = await store.get_team_costs(budgeted, day_start)
                for row in teams:
                    allowance = budgets.get(row["team"])
                    if allowance is None:
                        continue
                    spent = spending.get(row["team"], 0.0)
                    row["budget_daily"] = allowance
                    # The same figure the team's wall compares, with the
                    # estimated part named so the page can say so.
                    row["spent_today"] = round(spent, 4)
                    row["spent_today_estimated_usd"] = round(
                        await store.get_estimated_cost(day_start, "team", row["team"]), 4)
                    row["over_budget"] = spent >= allowance
        return JSONResponse(build_report(
            raw["daily"], raw["models"], raw["agents"], days, teams=teams, projects=projects))

    @app.get("/api/reports.csv")
    async def api_reports_csv(request: Request, days: int = 30,
                              tz_offset_minutes: int = 0,
                              project: str = "") -> Response:
        principal = await _require(request, ROLE_VIEWER)
        await _audit(principal, request, "export_reports_csv",
                     details=f"days={days} project={project or '-'}")
        days = max(1, min(days, 365))
        _since = time.time() - days * 86400
        store = request.app.state.store
        scope_ids, _ = await _project_session_scope(
            store, principal, _since, project, models_only=True)
        raw = await store.get_report_aggregates(_since, session_ids=scope_ids, models_only=True)
        add_cache_savings(raw["models"])

        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow([
            "model_id", "provider", "call_count", "cost_usd", "tokens_in",
            "tokens_out", "cache_read_tokens", "cache_write_tokens",
            "cache_savings_usd", "error_calls", "blocked_calls",
            "p50_latency_ms", "p95_latency_ms", "p99_latency_ms",
            "unpriced_calls", "cache_write_1h_tokens", "reasoning_tokens",
            "estimated_cost_usd",
        ])
        for m in raw["models"]:
            writer.writerow([
                m.get("model_id"),
                m.get("provider"),
                m.get("call_count"),
                m.get("cost_usd"),
                m.get("tokens_in"),
                m.get("tokens_out"),
                m.get("cache_read_tokens"),
                m.get("cache_write_tokens"),
                m.get("cache_savings_usd"),
                m.get("error_calls"),
                m.get("blocked_calls"),
                m.get("p50_latency_ms") if m.get("p50_latency_ms") is not None else "",
                m.get("p95_latency_ms") if m.get("p95_latency_ms") is not None else "",
                m.get("p99_latency_ms") if m.get("p99_latency_ms") is not None else "",
                m.get("unpriced_calls"), m.get("cache_write_1h_tokens"), m.get("reasoning_tokens"),
                m.get("estimated_cost_usd"),
            ])

        return Response(
            content=out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="agenticledger-models-{days}d.csv"'},
        )

    @app.get("/api/sessions/{session_id}/events")
    async def api_session_events(session_id: str, request: Request) -> JSONResponse:
        """The agent's own record of a session: what it ran on its machine,
        what was asked or denied, sub-agents, compaction, start and end.
        From hooks today; from telemetry and transcripts as they arrive."""
        principal = await _require(request, ROLE_VIEWER)
        scope = await _scope_for(request, principal)
        if not await scope.allows_group(request.app.state.store, "session", session_id):
            raise HTTPException(status_code=404, detail="session_id not found")
        store = request.app.state.store
        events = await store.get_agent_events(session_id)
        if not scope.unscoped:
            events = scope.part(await store.get_session(session_id), events)
        return JSONResponse(events)

    @app.get("/api/traces/{session_id}/steps")
    async def api_trace_steps(session_id: str, request: Request) -> JSONResponse:
        """One timeline for a trace: model calls, tool runs, sub-agents,
        turns, compactions and plain spans, as a tree with a start, an end,
        a status and a parent each, built from every source the ledger
        holds. Each link says whether the data named the parent ("id") or
        the step was placed inside a window ("time")."""
        principal = await _require(request, ROLE_VIEWER)
        store = request.app.state.store
        calls = await store.get_session(session_id)
        scope = await _scope_for(request, principal)
        if not scope.allows_calls(calls):
            raise HTTPException(status_code=404, detail="session_id not found")
        events = scope.part(calls, await store.get_agent_events(session_id))
        gateway_calls = scope.part(calls, await store.get_gateway_calls(session_id))
        if not calls and not events and not gateway_calls:
            raise HTTPException(status_code=404, detail="session_id not found")
        tools = await store.get_tool_executions(session_id)
        return JSONResponse(build_steps(calls, events, tools, gateway_calls))

    async def _session_records(request: Request, principal: Principal, session_id: str):
        """A session's calls and its tool gateway records, when it has either
        and the person may see it. Not found otherwise, never forbidden."""
        store = request.app.state.store
        calls = await store.get_session(session_id)
        scope = await _scope_for(request, principal)
        gateway_calls = (scope.part(calls, await store.get_gateway_calls(session_id))
                         if scope.allows_calls(calls) else [])
        if not calls and not gateway_calls or not scope.allows_calls(calls):
            raise HTTPException(status_code=404, detail="session_id not found")
        return calls, gateway_calls

    @app.get("/api/sessions/{session_id}/gateway-calls")
    async def api_session_gateway_calls(session_id: str, request: Request) -> JSONResponse:
        """What the tool gateway recorded for a session: each tool call,
        resource read and prompt request, with what went in, what came back
        and how it ended. Oldest first."""
        principal = await _require(request, ROLE_VIEWER)
        _, gateway_calls = await _session_records(request, principal, session_id)
        await _audit(principal, request, "view_gateway_calls", session_id)
        return JSONResponse(gateway_calls, headers={"Cache-Control": "no-store"})

    @app.get("/api/gateway-calls")
    async def api_gateway_calls(request: Request, q: str = "") -> JSONResponse:
        """Newest tool gateway records whose tool, server, agent, arguments
        or result contain the text (limit 1 to 500, default 50). Project
        visibility is applied before the limit."""
        principal = await _require(request, ROLE_VIEWER)
        limit, _ = _page_params(request)
        if not q.strip():
            return JSONResponse([])
        scope = await _scope_for(request, principal)
        found = await visible_search(request.app.state.store, q.strip(), limit, scope)
        await _audit(principal, request, "search", q.strip()[:200])
        return JSONResponse(found, headers={"Cache-Control": "no-store"})

    @app.get("/api/sessions/{session_id}/tools")
    async def api_session_tools(session_id: str, request: Request) -> JSONResponse:
        """Derived tool executions for a session — the proxy pairs each
        tool call with the result fed back in the following LLM call."""
        principal = await _require(request, ROLE_VIEWER)
        scope = await _scope_for(request, principal)
        if not await scope.allows_group(request.app.state.store, "session", session_id):
            raise HTTPException(status_code=404, detail="session_id not found")
        tools = await request.app.state.store.get_tool_executions(session_id)
        return JSONResponse(tools)

    @app.get("/api/runs/{run_id}")
    async def api_run_status(run_id: str, request: Request) -> JSONResponse:
        """Run status for loop runners: poll this between iterations and stop
        when status is 'complete' (completion promise seen) or on budget."""
        principal = await _require(request, ROLE_VIEWER)
        store = request.app.state.store
        run = await _run_in_scope(request, principal, run_id)
        ended = await store.get_run_end_markers([run["run_id"]])
        # #76 — the detail view must know the run's custom name too, or a
        # renamed run reads as two different runs (tile vs header).
        run = _annotate_labels([run], await store.get_labels("run"), "run_id",
                               await store.get_project_rules())[0]
        # Burn rate for the spend meter: the last hour's cost, so the
        # detail can say "at this pace" honestly (0 when quiet).
        with suppress(Exception):
            run["burn_last_hour_usd"] = round(
                await store.get_run_recent_cost(run_id, time.time() - 3600), 6)
        return JSONResponse(_with_run_status(
            run, loop_run_gap_seconds,
            explicitly_ended=_end_marker_holds(run, ended.get(run["run_id"])),
            stopped=run["run_id"] in request.app.state.stopped_runs))

    @app.get("/api/runs/{run_id}/iterations")
    async def api_run_iterations(run_id: str, request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_VIEWER)
        await _run_in_scope(request, principal, run_id)
        iterations = await request.app.state.store.get_run_iterations(run_id)
        return JSONResponse(iterations)

    @app.get("/api/runs/{run_id}/calls")
    async def api_run_calls(run_id: str, request: Request) -> JSONResponse:
        """The anatomy of a run: every call in order, slim. Enough to draw
        the loop's shape (which conversation, which iteration, how much
        context the model read, what it did next) without shipping
        message bodies. Full calls stay at /session/{id}."""
        principal = await _require(request, ROLE_VIEWER)
        await _run_in_scope(request, principal, run_id)
        calls = await request.app.state.store.get_run_calls(run_id)
        return JSONResponse([_anatomy_row(c) for c in calls])

    @app.get("/api/runs/{run_id}/cache-audit")
    async def api_run_cache_audit(run_id: str, request: Request) -> JSONResponse:
        """The cache audit (#113): the repeat-discount this run was eligible
        for and did not receive — exact where the provider reported cache
        traffic, a stated-method estimate where it never did, and always a
        reason with a one-line fix."""
        principal = await _require(request, ROLE_VIEWER)
        await _run_in_scope(request, principal, run_id)
        calls = await request.app.state.store.get_run_calls(run_id)
        if not calls:
            raise HTTPException(status_code=404, detail="run_id not found")
        from .cache_audit import audit_run
        return JSONResponse({"run_id": run_id, **audit_run(calls)})

    @app.get("/api/runs/{run_id}/flags")
    async def api_run_flags(run_id: str, request: Request) -> JSONResponse:
        """The calls behind a run's flagged count, with enough context to
        understand each flag (session, iteration, step, tool calls)."""
        principal = await _require(request, ROLE_VIEWER)
        await _run_in_scope(request, principal, run_id)
        flags = await request.app.state.store.get_flagged_calls(run_id)
        return JSONResponse(flags)

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str, request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_EDITOR)
        await _flush_prior_captures()
        _visible = await _scope_for(request, principal)
        if not await _visible.allows_group(request.app.state.store, "session", session_id):
            raise HTTPException(status_code=404, detail="session_id not found")
        # Record before the effect: under AGENTICLEDGER_AUDIT_STRICT an
        # unrecordable deletion must not happen. The count is in the reply.
        await _audit(principal, request, "delete_session", session_id, "requested")
        async with _erasure_lock:
            counts = await request.app.state.store.delete_sessions([session_id])
            gateway.clear()
        if not any(counts.values()):
            raise HTTPException(status_code=404, detail="session_id not found")
        return JSONResponse({"deleted": counts["calls_deleted"], **counts})

    @app.delete("/api/users/{user_id}")
    async def erase_user(user_id: str, request: Request) -> JSONResponse:
        """Erase a user's calls and the tool executions tied to those calls."""
        principal = await _require(request, ROLE_ADMIN)
        if principal.projects is not None:
            raise HTTPException(status_code=403, detail="User erasure requires an unscoped admin")
        await _flush_prior_captures()
        await _audit(principal, request, "erase_user", user_id, "requested")
        async with _erasure_lock:
            counts = await request.app.state.store.delete_user_records(user_id)
            gateway.clear()
        return JSONResponse({"deleted": counts["calls_deleted"], **counts})

    @app.get("/api/audit")
    async def get_audit(request: Request, limit: int = 100, action: str = "",
                        actor: str = "", target: str = "",
                        since: Optional[float] = None, until: Optional[float] = None,
                        before_seq: Optional[int] = None) -> JSONResponse:
        """The audit trail, newest first. Filter by action, actor, target
        (substring), since/until (unix seconds); page with before_seq (the
        smallest seq already seen). Rows carry seq, prev_hash, row_hash."""
        principal = await _require(request, ROLE_ADMIN)
        if principal.projects is not None:
            raise HTTPException(403, "The audit trail requires fleet access.")
        entries = await request.app.state.store.list_audit(
            limit=max(1, min(limit, 1000)), action=action or None,
            actor=actor or None, target=target or None,
            since=since, until=until, before_seq=before_seq)
        return JSONResponse(entries)

    @app.get("/api/audit/verify")
    async def verify_audit(request: Request) -> JSONResponse:
        """Walk the hash chain and name the first break, if any. `keyed`
        says whether the chain is HMAC-keyed (a database writer without the
        key cannot re-chain) or a plain sha256 chain (catches edits, not a
        determined writer with database access)."""
        principal = await _require(request, ROLE_ADMIN)
        if principal.projects is not None:
            raise HTTPException(403, "The audit trail requires fleet access.")
        result = await request.app.state.store.verify_audit_chain()
        await _audit(principal, request, "verify_audit",
                     details=("ok" if result["ok"] else f"break at seq {result['first_break']}"))
        return JSONResponse(result)

    @app.get("/api/notifications")
    async def api_notifications(request: Request, limit: int = 50) -> JSONResponse:
        """Delivery history: every notification sent, whether it landed,
        after how many tries, and why not."""
        principal = await _require(request, ROLE_VIEWER)
        rows = await request.app.state.store.list_notifications(max(1, min(int(limit), 500)))
        scope = await _scope_for(request, principal)
        if not scope.unscoped:
            kept = []
            for r in rows:
                kind, target = r.get("target_kind"), r.get("target_id")
                if not target:
                    continue   # fleet-wide events are not a scoped person's business
                if kind in ("run", "session") and await scope.allows_group(request.app.state.store, kind, target):
                    kept.append(r)
            rows = kept
        return JSONResponse({
            "enabled": _notifier.enabled,
            "format": _notifier.format if _notifier.enabled else None,
            "rows": rows,
        })

    @app.post("/api/notifications/test")
    async def api_notifications_test(request: Request) -> JSONResponse:
        """Send a test notification now and report how it went, so wiring
        Slack takes one click instead of a night of waiting."""
        principal = await _require_fleet(request, ROLE_EDITOR)
        await _audit(principal, request, "notify_test", None, "test notification sent")
        if not _notifier.enabled:
            return JSONResponse({"sent": False,
                                 "reason": "No webhook configured: set "
                                           "AGENTICLEDGER_ALERT_WEBHOOK_URL and restart."})
        row = await _notifier.send({
            "type": "test",
            "message": "Test notification from Agentic Ledger: if you can read this, "
                       "alerts will reach you here.",
        }, wait=True)
        return JSONResponse({"sent": bool(row and row["status"] == "delivered"),
                             "format": _notifier.format, "row": row})

    @app.get("/api/share")
    async def api_share(request: Request) -> JSONResponse:
        """Pairing info for another device. Links carry the key (in the
        URL fragment, which never reaches a server), so this sits behind
        the admin gate (open-local counts)."""
        await _require_fleet(request, ROLE_ADMIN)
        from agenticledger import service as _svc
        key = None if _auth_enabled else _pairing_key
        port = request.url.port or 8000
        ip = _svc._lan_ip()
        # The key rides in the fragment: a browser never sends it to the
        # server, so it stays out of access logs, proxies and Referers.
        suffix = f"/app#key={key}" if key else "/app"
        tunnel = None
        if _svc.SHARE_PID_FILE.exists():
            try:
                pid = int(_svc.SHARE_PID_FILE.read_text().strip())
                if _svc._alive(pid):
                    import re as _re
                    m = _re.search(r"https://[a-z0-9-]+\.trycloudflare\.com",
                                   _svc.SHARE_LOG_FILE.read_text())
                    if m:
                        tunnel = m.group(0) + suffix
            except (OSError, ValueError):
                pass
        return JSONResponse({
            "keyed": key is not None,
            "wifi_url": f"http://{ip}:{port}{suffix}" if ip and not _local_only else None,
            "tunnel_url": tunnel,
            # Why there is no same-network link, and the command that opens
            # the ledger to the network. Null when a link can work.
            "local_only": _svc.local_only_note() if _local_only else None,
        })

    @app.get("/api/share/qr.svg")
    async def api_share_qr(request: Request, which: str = "wifi") -> Response:
        """The pairing link as a QR code, drawn by the server (it already
        owns the qrcode library) so the SPA ships no QR code of its own."""
        await _require_fleet(request, ROLE_ADMIN)
        info = json.loads((await api_share(request)).body)
        target = info.get("tunnel_url") if which == "tunnel" else info.get("wifi_url")
        if not target:
            raise HTTPException(status_code=404, detail=f"no {which} link available")
        import io as _io

        import qrcode
        import qrcode.image.svg
        img = qrcode.make(target, image_factory=qrcode.image.svg.SvgPathImage)
        buf = _io.BytesIO()
        img.save(buf)
        return Response(buf.getvalue(), media_type="image/svg+xml")

    @app.get("/api/whoami")
    async def api_whoami(request: Request) -> JSONResponse:
        """What is the key I'm holding? Answers for any valid credential —
        including team cards, which can't open the dashboard but deserve a
        clear "this is team X's agent card" instead of a bare 401."""
        if not _auth_enabled:
            # The remote guard applies here too — otherwise a keyless remote
            # caller is TOLD "all open" while every data endpoint refuses it.
            if not _open_access_allowed(request):
                await _audit(None, request, "auth_failed", request.url.path,
                             "401: remote access without the pairing key",
                             actor_source="rejected")
                raise HTTPException(
                    status_code=401,
                    detail="Remote access needs the key. On the machine running "
                           "the ledger: agenticledger share prints the pairing link.")
            local = _trusted_local(request)
            return JSONResponse({"auth": False, "role": ROLE_ADMIN,
                                 "source": "open" if local else "pairing-key",
                                 "name": None, "team": None, "dashboard": True})
        principal = await _authenticate(request)
        if principal is None:
            await _audit(None, request, "auth_failed", request.url.path,
                         "401: no valid credential", actor_source="rejected")
            raise HTTPException(status_code=401, detail="Unauthorized")
        is_card = principal.role == ROLE_INGEST
        return JSONResponse({
            "auth": True,
            "role": principal.role,
            "source": principal.source,
            "name": principal.name,
            "team": principal.name if is_card else None,
            "personal_keys": personal_keys and principal.source == "sso",
            "dashboard": role_satisfies(principal.role, ROLE_VIEWER),
            "person_id": principal.person_id,
            "projects": (sorted(p for p in principal.projects if not p.startswith(people.OWN))
                         if principal.projects is not None else None),
            "own_only": any(p.startswith(people.OWN) for p in principal.projects or ()),
        })

    async def _token_admin(request):
        principal = await _require(request, ROLE_ADMIN)
        if principal.projects is not None:
            raise HTTPException(403, "Credential management requires fleet access.")
        return principal

    # ── API token management (admin only) ─────────────────────────────────────

    @app.post("/api/tokens")
    async def create_api_token(request: Request) -> JSONResponse:
        principal = await _token_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        name = (body.get("name") or "").strip()
        role = (body.get("role") or ROLE_VIEWER).strip()
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        if not valid_role(role):
            raise HTTPException(status_code=400, detail=f"invalid role: {role!r} (viewer|editor|admin|ingest)")
        budget_daily = body.get("budget_daily")
        if budget_daily is not None:
            if role != ROLE_INGEST:
                raise HTTPException(status_code=400,
                                    detail="budget_daily applies to ingest tokens (team cards)")
            try:
                if isinstance(budget_daily, bool):
                    raise ValueError
                budget_daily = float(budget_daily)
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(status_code=400, detail="budget_daily must be a number") from None
            if not 0 < budget_daily < math.inf:
                raise HTTPException(status_code=400, detail="budget_daily must be positive")
        card_lists: dict[str, Optional[str]] = {}
        for field in LIST_FIELDS:
            raw = body.get(field)
            if raw is None:
                continue
            if role != ROLE_INGEST:
                raise HTTPException(status_code=400,
                                    detail=f"{field} applies to ingest tokens (team cards)")
            if not isinstance(raw, (str, list)):
                raise HTTPException(status_code=400,
                                    detail=f"{field} must be a list of patterns or a "
                                           "comma-separated string")
            if isinstance(raw, list) and not all(isinstance(x, str) for x in raw):
                raise HTTPException(status_code=400, detail=f"{field} patterns must be strings")
            card_lists[field] = ",".join(parse_list(raw)) or None
        expires_in_days = body.get("expires_in_days")
        created_at = time.time()
        expires_at = created_at + float(expires_in_days) * 86400 if expires_in_days else None
        raw, token_hash = generate_token()
        token_id = str(uuid.uuid4())
        person_id = body.get("person_id")
        if person_id is not None and role != ROLE_INGEST:
            raise HTTPException(status_code=400, detail="person_id applies to ingest tokens (team cards)")
        person_id = await people.owner(request.app.state.store, person_id)
        await _audit(principal, request, "create_token", token_id, f"role={role} name={name}"
                     + (f" person={person_id}" if person_id else ""))
        await request.app.state.store.create_token(
            token_id, name, token_hash, role, created_at, expires_at, budget_daily,
            policy=card_lists or None, person_id=person_id,
        )
        # The raw token is returned exactly once; only its hash is stored.
        return JSONResponse({
            "token_id": token_id, "name": name, "role": role,
            "token": raw, "expires_at": expires_at, "budget_daily": budget_daily, "person_id": person_id,
            **{f: parse_list(card_lists.get(f)) for f in LIST_FIELDS},
            "note": "Store this token now — it is shown only once.",
        }, status_code=201, headers={"Cache-Control": "no-store"})

    @app.get("/api/tokens")
    async def list_api_tokens(request: Request) -> JSONResponse:
        await _token_admin(request)
        return JSONResponse(await request.app.state.store.list_tokens())

    @app.delete("/api/tokens/{token_id}")
    async def revoke_api_token(token_id: str, request: Request) -> JSONResponse:
        principal = await _token_admin(request)
        await _audit(principal, request, "revoke_token", token_id)
        revoked = await request.app.state.store.revoke_token(token_id, time.time())
        if not revoked:
            raise HTTPException(status_code=404, detail="token_id not found or already revoked")
        return JSONResponse({"revoked": True})

    @app.get("/api/search")
    async def api_search(request: Request, q: str = "") -> JSONResponse:
        """Newest matching calls (limit 1–500, default 50). Apply all literal,
        case-insensitive field filters and project visibility before limiting."""
        principal = await _require(request, ROLE_VIEWER)
        limit, _ = _page_params(request)
        if not q.strip():
            return JSONResponse([])
        filters = {key: value
                   for key in ("agent", "model", "project", "run", "trace", "session")
                   if (value := request.query_params.get(key, "").strip())}
        results = await request.app.state.store.search(
            q.strip(), limit=limit, filters=filters, projects=principal.projects)
        await _audit(principal, request, "search", q.strip()[:200])
        return JSONResponse(results)

    @app.get("/explain/{action_id}")
    async def explain(action_id: str, request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_VIEWER)
        record = await request.app.state.store.get(action_id)
        if record is None or not (await _scope_for(request, principal)).allows_row(record):
            raise HTTPException(status_code=404, detail="action_id not found")
        await _audit(principal, request, "explain", action_id)
        return JSONResponse(record)

    @app.get("/session/{session_id}")
    async def session(session_id: str, request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_VIEWER)
        records = await request.app.state.store.get_session(session_id)
        if not records or not (await _scope_for(request, principal)).allows_calls(records):
            raise HTTPException(status_code=404, detail="session_id not found")
        await _audit(principal, request, "view_session", session_id)
        return JSONResponse(records)

    # ── Compliance export ─────────────────────────────────────────────────────

    @app.get("/export/{session_id}")
    async def export_json(session_id: str, request: Request) -> Response:
        principal = await _require(request, ROLE_VIEWER)
        calls, gateway_calls = await _session_records(request, principal, session_id)
        await _audit(principal, request, "export_session", session_id)
        export = build_export(session_id, calls, gateway_calls)
        filename = f"agenticledger-{session_id[:16]}.json"
        return Response(
            content=json.dumps(export, indent=2, default=str),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/export/{session_id}/report")
    async def export_report(session_id: str, request: Request) -> HTMLResponse:
        principal = await _require(request, ROLE_VIEWER)
        calls, gateway_calls = await _session_records(request, principal, session_id)
        await _audit(principal, request, "export_report", session_id)
        export = build_export(session_id, calls, gateway_calls)
        return HTMLResponse(render_html_report(export))

    # ── MCP ──────────────────────────────────────────────────────────────────

    platform = Platform(billing_config, secret_env("AGENTICLEDGER_BILLING_KEY"), {
        "dashboard": _auth_enabled, "ingest": bool(_ingest_key), "audit": _audit_enabled,
        "keyed_audit": bool(_audit_hmac_key), "shared_budgets": governance.shared,
    })
    if platform.plan and platform.key in (_api_key, _ingest_key, _audit_hmac_key):
        raise ValueError("Use a dedicated billing signing key.")
    platform.install(app, _require, _audit)
    shield = Shield(guardrail_config)

    @app.get("/api/guardrails")
    async def guardrails_summary(request: Request) -> JSONResponse:
        await _require(request, ROLE_VIEWER)
        return JSONResponse(shield.summary(), headers={"Cache-Control": "no-store"})

    agents = AgentGateway(agent_config, _auth_enabled, audit_enabled, agent_source)
    async def _run_is_stopped(run_id: str) -> bool:
        if distributed:
            app.state.stopped_runs = set(await app.state.store.get_labels("stopped"))
        return run_id in app.state.stopped_runs

    agents.install(app, _require, _audit, leader, ToolRecorder(app, _capture_level, _redactor), _run_is_stopped, shield,
                   (_api_key, _ingest_key, _audit_hmac_key, platform.key),
                   signin={"signed_in_person": _signin_principal, "same_origin": _same_origin, "public_base": _public_base,
                           "ways": ([(display_name(oidc_config), "/auth/login")] if _oidc is not None else [])
                           + [(w.name, f"/auth/{w.id}/login") for w in _ways.values()]} if _people_sign_in else None)
    app.state.agents = agents

    @app.post("/mcp")
    async def mcp(request: Request) -> JSONResponse:
        principal = await _require(request, ROLE_VIEWER)
        # A model reading the ledger through MCP is a read like any other;
        # name the tool so the trail says what was asked, not just that
        # something was. The body is cached, so handle_mcp reads it again.
        target = None
        with suppress(Exception):
            body = await request.json()
            method = body.get("method") if isinstance(body, dict) else None
            params = body.get("params") if isinstance(body, dict) else None
            target = (params.get("name") if method == "tools/call" and isinstance(params, dict)
                      else method)
        await _audit(principal, request, "mcp_call", target)
        return await handle_mcp(request, scope=await _scope_for(request, principal))

    # ── OTLP ingest (OTel-native frameworks) ─────────────────────────────────
    # Registered before the catch-all proxy so OTLP paths never forward
    # upstream. GenAI spans become ledger calls; logs/metrics are acked so
    # exporters don't buffer and retry forever.

    def _key_owner(request: Request) -> Optional[str]:
        return (getattr(request.state, "card", None) or {}).get("person_id")

    async def _check_ingest_gate(request: Request) -> Optional[JSONResponse]:
        supplied = request.headers.get("x-agenticledger-ingest-key")
        if supplied:
            if _ingest_key and hmac.compare_digest(supplied, _ingest_key):
                return None
            card = await request.app.state.store.get_token_by_hash(hash_token(supplied))
            if card and _token_is_valid(card) and card.get("role") == ROLE_INGEST:
                request.state.card = card
                return None
            # Same rule as the relay: a presented-but-dead credential gets a
            # final 403 (401 invites credential-refresh retry bursts).
            await _audit(None, request, "ingest_rejected", request.url.path,
                         "403: dead or unknown ingest key or team card",
                         actor_source="rejected")
            return JSONResponse(
                {"error": {"type": "permission_error",
                           "message": "This Agentic Ledger ingest key or team card "
                                      "is invalid or has been revoked."}},
                status_code=403,
            )
        if _ingest_key:
            return JSONResponse(
                {"error": {"type": "unauthorized",
                           "message": "Missing x-agenticledger-ingest-key."}},
                status_code=401,
            )
        if _forged_browser_write(request):
            return JSONResponse(_FORGED_WRITE, status_code=403)
        return None

    def _otlp_ack(request: Request) -> Response:
        """Success response in the caller's encoding. An empty protobuf body
        is a valid Export*ServiceResponse meaning full success."""
        if "protobuf" in (request.headers.get("content-type") or ""):
            return Response(content=b"", media_type="application/x-protobuf")
        return JSONResponse({"partialSuccess": {}})

    async def _otlp_payload(request: Request, kind: str):
        """Decode an OTLP request body (JSON or protobuf) to the JSON dict
        shape, or return an error Response."""
        content_type = request.headers.get("content-type") or ""
        if "protobuf" in content_type:
            try:
                payload = decode_otlp_protobuf(await request.body(), kind)
            except Exception:
                return JSONResponse({"error": "invalid protobuf payload"}, status_code=400)
            if payload is None:
                return JSONResponse(
                    {"error": "http/protobuf ingest needs opentelemetry-proto — "
                              "install agentic-ledger[otel], or set "
                              "OTEL_EXPORTER_OTLP_PROTOCOL=http/json on the exporter."},
                    status_code=415,
                )
            return payload
        if "json" in content_type:
            try:
                payload = await request.json()
            except Exception:
                return JSONResponse({"error": "invalid JSON"}, status_code=400)
            return payload if isinstance(payload, dict) else {}
        return JSONResponse(
            {"error": "Unsupported content-type — the OTLP JSON and protobuf "
                      "encodings are accepted."},
            status_code=415,
        )

    @app.post("/v1/traces")
    async def otlp_traces(request: Request) -> Response:
        denied = await _check_ingest_gate(request)
        if denied:
            return denied
        payload = await _otlp_payload(request, "traces")
        if isinstance(payload, Response):
            return payload

        store = request.app.state.store
        saved = 0
        for call in extract_otlp_calls(payload):
            meta = people.owned(getattr(request.state, "card", None), call["meta"])
            status_code = meta.pop("status_code", 200)
            error_detail = captured_error(meta.pop("error_detail", None), _capture_level, _redactor)
            try:
                await store.save(
                    call["action_id"], call["req"], call["resp"],
                    status_code=status_code, error_detail=error_detail, **meta,
                )
                saved += 1
                app.state.capture_persisted += 1
                with suppress(Exception):
                    await broadcaster.broadcast({
                        "type": "call",
                        "action_id": call["action_id"],
                        "session_id": meta.get("session_id"),
                        "status_code": status_code,
                        "budget_warning": False,
                    })
            except Exception:
                # Duplicate action_id (re-exported batch) or storage hiccup —
                # OTLP delivery is at-least-once, so duplicates are expected.
                pass
        # The rest of the tree (tool runs, agent invocations, plain spans)
        # keeps its parent links, so the timeline shows what the exporter saw.
        spans = extract_otlp_spans(payload)
        if spans:
            apply_event_policy(spans, _capture_level, _redactor)
            for span in spans:
                span["person_id"] = _key_owner(request)
            with suppress(Exception):
                await store.save_agent_events(spans)
        return _otlp_ack(request)

    @app.post("/v1/logs")
    async def otlp_logs(request: Request) -> Response:
        """Tool-result events (e.g. Claude Code's on-machine audit trail)
        become tool_executions rows; everything else is acknowledged."""
        denied = await _check_ingest_gate(request)
        if denied:
            return denied
        with suppress(Exception):
            payload = await _otlp_payload(request, "logs")
            if isinstance(payload, dict):
                events = extract_otlp_tool_events(payload)
                if events:
                    # Same capture policy as the proxy path: tool arguments
                    # are content, whichever door they arrive through.
                    apply_tool_execution_policy(events, _capture_level, _redactor)
                    with suppress(Exception):
                        await request.app.state.store.save_tool_executions(events)
                if telemetry_calls:
                    # Telemetry-only mode: the agent's own account of each
                    # model call, for laptops where the proxy cannot sit in
                    # the request path. Metadata level, no refusals.
                    store = request.app.state.store
                    for call in extract_otlp_api_requests(payload):
                        meta = people.owned(getattr(request.state, "card", None), call["meta"])
                        status_code = meta.pop("status_code", 200)
                        error_detail = captured_error(meta.pop("error_detail", None),
                                                      _capture_level, _redactor)
                        try:
                            await store.save(call["action_id"], call["req"], call["resp"],
                                             status_code=status_code,
                                             error_detail=error_detail, **meta)
                            app.state.capture_persisted += 1
                            with suppress(Exception):
                                await broadcaster.broadcast({
                                    "type": "call", "action_id": call["action_id"],
                                    "session_id": meta.get("session_id"),
                                    "status_code": status_code, "budget_warning": False,
                                })
                        except Exception:
                            pass   # at-least-once delivery: duplicates are expected
        return _otlp_ack(request)

    @app.post("/v1/hooks/claude-code")
    async def hooks_claude_code(request: Request) -> Response:
        """Claude Code hook events (http-type hooks) become agent events:
        tools run with their input, output and duration, permissions asked
        or denied, sub-agents, compaction, session start and end. The
        session id is the one the proxy records for the same session, so
        the two halves of the record meet. Always an empty 200: the ledger
        records, it never steers the agent, and a hook that could fail
        would be a hook that could block."""
        denied = await _check_ingest_gate(request)
        if denied:
            return denied
        try:
            body = json.loads(await request.body() or b"{}")
        except Exception:
            return Response(status_code=200)
        event = event_from_hook(body, time.time())
        if event is None:
            return Response(status_code=200)
        try:
            apply_event_policy([event], _capture_level, _redactor)
            event["person_id"] = _key_owner(request)
            await request.app.state.store.save_agent_events([event])
        except Exception as exc:  # recording must never fail the agent
            logger.warning("agent event not recorded: %s", exc)
            return Response(status_code=200)
        with suppress(Exception):
            await broadcaster.broadcast({
                "type": "agent_event", "session_id": event["session_id"],
                "event": event["event"], "tool_name": event.get("tool_name"),
            })
        return Response(status_code=200)

    @app.post("/v1/metrics")
    async def otlp_metrics_ack(request: Request) -> Response:
        denied = await _check_ingest_gate(request)
        if denied:
            return denied
        return _otlp_ack(request)

    # ── Transparent proxy ────────────────────────────────────────────────────

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def proxy(request: Request, path: str) -> Response:
        if request.scope.get("ledger.dashboard_only"):
            return Response(status_code=404)
        # Until the stream or capture worker takes ownership, every early
        # return, cancellation or exception must give back the admission hold.
        with ExitStack() as admission:
            return await _forward(request, path, admission)

    async def _forward(request: Request, path: str, admission: ExitStack) -> Response:
        # One tidy address for everything that follows: what is judged below
        # is the same string that is sent upstream. Repeated slashes are
        # dropped here, because an HTTP client reads a leading // as a host
        # name and would send the rest somewhere else.
        path = re.sub(r"/{2,}", "/", path).lstrip("/")
        if path == "api/managed" or path.startswith("api/managed/"):
            raise HTTPException(404, "Unknown managed gateway endpoint.")
        if _unsendable(path):
            raise HTTPException(400, "This address contains a . or .. segment.")
        # A misdirected agent bearer must never travel to a model provider.
        if any(part.startswith(AGENT_PREFIX)
               for value in request.headers.getlist("authorization") for part in value.split()):
            raise HTTPException(403, "Agent credentials are only valid at agent endpoints.")
        # Proxy-ingest auth: the shared env key or a team card (an
        # ingest-role token) opens the door. A team card additionally
        # attributes every call to its team and can carry its own daily
        # budget — the allowance-card model.
        team_name: Optional[str] = None
        card: Optional[dict] = None
        team_budget: Optional[float] = None
        card_policy: Optional[Policy] = None
        supplied_ingest = request.headers.get("x-agenticledger-ingest-key")
        managed = path == "ai/v1/chat/completions" and request.method == "POST"
        auth_headers = request.headers.getlist("authorization")
        if any("agl_" in v for k in ("x-api-key", "api-key", "x-goog-api-key")
               for v in request.headers.getlist(k)):
            raise HTTPException(403, "Use a virtual key as a bearer credential.")
        if managed:
            if not universal.routes:
                raise HTTPException(404, "Managed gateway disabled.")
            path = "v1/chat/completions"
            parts = auth_headers[0].split() if len(auth_headers) == 1 else []
            if (len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].startswith("agl_")
                    or supplied_ingest or "origin" in request.headers or request.url.query):
                raise HTTPException(401, "Supply one virtual team bearer key from a server client.")
            supplied_ingest = parts[1]
        elif path == "ai" or path.startswith("ai/") or any("agl_" in h for h in auth_headers):
            raise HTTPException(403, "Use a virtual bearer key only on /ai/v1/chat/completions.")
        if supplied_ingest and (managed or not (_ingest_key and hmac.compare_digest(supplied_ingest, _ingest_key))):
            card = await request.app.state.store.get_token_by_hash(hash_token(supplied_ingest))
            if card and _token_is_valid(card) and card.get("role") == ROLE_INGEST:
                team_name = None if people.personal(card) else card.get("name")
                team_budget = card.get("budget_daily")
                card_policy = Policy.from_card(card)
            else:
                # A key was presented and it is neither the shared key nor a
                # live card. 403, not 401: 401 means "authenticate again" and
                # sends agents into credential-refresh retry bursts; 403 is
                # final. Enforced even when the relay is otherwise open — a
                # revoked card must not silently pass as anonymous traffic.
                await _audit(None, request, "ingest_rejected", f"/{path}",
                             "403: dead or unknown ingest key or team card",
                             actor_source="rejected")
                return JSONResponse(
                    {"error": {
                        "type": "permission_error",
                        "message": "This Agentic Ledger ingest key or team card "
                                   "is invalid or has been revoked.",
                    }},
                    status_code=403,
                )
        elif _ingest_key and not supplied_ingest:
            return JSONResponse(
                {"error": {
                    "type": "unauthorized",
                    "message": "Missing x-agenticledger-ingest-key.",
                }},
                status_code=401,
            )
        # A page on another site can only send a request with no key of any
        # kind (a browser will not attach one across sites). Refuse it: the
        # call would land in the record as if an agent had made it.
        if not supplied_ingest and _forged_browser_write(
                request, own_key=any(name in request.headers for name in _CALLER_KEY_HEADERS)):
            return JSONResponse(_FORGED_WRITE, status_code=403)

        # Path-segment run attribution: /r/<run_id>/<iteration>/<real path>.
        # For clients that can only set a base URL and no custom headers —
        # `agenticledger run` points ANTHROPIC_BASE_URL/OPENAI_BASE_URL here.
        path_run_id: Optional[str] = None
        path_iteration: Optional[str] = None
        if path.startswith("r/"):
            seg = path.split("/", 3)
            if len(seg) == 4 and seg[3]:
                path_run_id, path_iteration, path = seg[1], seg[2], seg[3]

        # The ledger signs direct Bedrock calls with its own AWS credentials.
        # Lend them only to a trusted local caller or a validated ingest
        # credential. Check after stripping /r/... and before parsing the
        # body, including streaming and non-JSON requests. In gateway mode
        # the ledger signs nothing, the caller's own headers travel, and no
        # key is needed. With no AWS credentials the ledger has nothing
        # to lend either, and the caller gets the message that says so.
        # The answer is decided once, here, and holds for the whole request:
        # credentials that appear while the body is still arriving are not
        # lent to a caller who was not entitled when the request began.
        _bedrock_not_lent = JSONResponse({"error": {
            "type": "permission_error",
            "message": "This ledger signs Bedrock calls with its own AWS credentials, "
                       "so a caller that is not on the ledger's own machine needs an "
                       "ingest key or team card (x-agenticledger-ingest-key)."}},
            status_code=403)
        bedrock_entitled = not (
            _is_bedrock(path) and not supplied_ingest
            and getattr(request.app.state, "client_bedrock_gateway", None) is None
            and not (_same_site_browser(request) and _trusted_local(request)))
        if not bedrock_entitled:
            if getattr(request.app.state, "bedrock_signer", None) is None:
                _retry_bedrock_signer(request.app)
            if getattr(request.app.state, "bedrock_signer", None) is not None:
                return _bedrock_not_lent

        # Enforce the actual byte count, including chunked uploads.
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > relay_max_bytes:
                return JSONResponse({"error": {"type": "request_too_large",
                                                "message": "Relay request exceeds the configured byte limit."}},
                                    status_code=413)
            payload.extend(chunk)
        body_bytes = bytes(payload)
        del payload

        # Parse the request body exactly once — streaming detection, budget
        # capture, and normalization all need it, and coding-agent bodies can
        # be megabytes of context.
        body_json: Optional[dict] = None
        kind = _call_path(path)
        if request.method == "POST" and (kind in _CAPTURED_PATHS or providers.captures(path)):
            parsed = None
            with suppress(ValueError, RecursionError):
                parsed = json.loads(body_bytes)
                if isinstance(parsed, dict):
                    body_json = parsed
            counting = kind in _COUNT_TOKENS_PATHS
            bare = path.strip("/") in _BARE_TAILS
            if bare and (isinstance(parsed, list) or (body_json is not None and "model" not in body_json)):
                body_json = None        # a readable body that names no model: not a model call
            elif body_json is None and not counting:
                # A body the ledger cannot read cannot be recorded or checked
                # against any limit, and some servers would still answer it
                # (a form, trailing bytes, a number Python refuses). It does
                # not go out.
                if governance.rules or governance.shared:
                    await _audit(None, request, "policy_denied", details="invalid request body",
                                 actor_source="ingest")
                    return JSONResponse({"error": {"type": "policy_denied", "message": "Expected a JSON object."}},
                                        status_code=400)
                return JSONResponse({"error": {"type": "invalid_request", "message":
                                     "Expected a JSON object, not compressed. The ledger does not pass "
                                     "on a model call it cannot read."}}, status_code=400)
            elif body_json is not None and not counting:
                model = body_json.get("model")
                readable = model is None or isinstance(model, str)
                if readable:
                    # The same reading every limit and the record depend on.
                    # A body it cannot make sense of would go out unrecorded.
                    try:
                        normalize_request(body_json, path)
                    except Exception:
                        readable = False
                if not readable:
                    return JSONResponse({"error": {"type": "invalid_request", "message":
                                         "The ledger could not read this request as a model call "
                                         "(check the types of model, messages, input or prompt)."}},
                                        status_code=400)

        async def incident(direction, reason):
            await _audit(None, request, "guardrail", team_name, f"{direction} · {reason}",
                         actor_source="ingest", required=True)

        streamed = None
        if managed:
            if body_json and body_json.get("stream") is True:
                asked = body_json.get("stream_options")
                streamed = {"usage": isinstance(asked, dict) and asked.get("include_usage") is True}
            body_json, pool = await universal.prepare(body_json, team_name, incident)
            if distributed:
                store = request.app.state.store
                await refresh_stop(request.app.state)
                request.app.state.stopped_runs = set(await store.get_labels("stopped"))

        is_llm_path = body_json is not None
        is_count_tokens = is_llm_path and kind in _COUNT_TOKENS_PATHS
        is_streaming = is_llm_path and not is_count_tokens and providers.streams(path, body_json)
        is_llm_call = is_llm_path and not is_streaming

        action_id = str(uuid.uuid4()) if is_llm_path else None
        meta = people.owned(card, _extract_meta(request, body_json))
        meta["team"] = team_name
        if path_run_id and not meta.get("run_id"):
            meta["run_id"] = path_run_id
            if meta.get("iteration") is None:
                meta["iteration"] = _int_or_none(path_iteration)

        async def _file_refusal(error_type: str, reason: str, *,
                                status: Optional[int] = None,
                                headers: Optional[dict[str, str]] = None,
                                run_id: Optional[str] = None) -> JSONResponse:
            """Every refusal at the wall leaves a record: one rail for the
            stop, the lists, rate limits, loop guards, the kill switch and
            run ceilings. Captured with a "blocked:" detail (amber in the
            dashboard, never an agent error, zero cost), counted by reason
            in /metrics, and filed under the run the tracker resolves so
            an inferred run's refusals land where the operator is looking,
            numbered as the iteration the loop was attempting. The tracker
            must see refusals too: without this, the session's follow-up
            calls (client retries, companion calls) resolve to nothing and
            sail through the wall, and the loop's next iterations launder
            into a fresh auto-run (#77/#78, both observed live)."""
            status = budget_status if status is None else status
            _count_refusal(request.app, error_type)
            _notify_blocked(error_type, reason, run_id or meta.get("run_id"),
                            meta.get("session_id"))
            try:
                canonical_req = normalize_request(body_json, path)
                attribution = _attribution.resolve(
                    {**meta, "run_id": run_id} if run_id else meta, canonical_req)
                filed_run = run_id or attribution.run_id
                blocked_iteration = _attribution.commit_refusal(
                    attribution, canonical_req, meta)
                blocked_resp = _refusal_response()
                apply_capture_policy(canonical_req, blocked_resp, _capture_level, _redactor)
                filed_meta = {**meta, "run_id": filed_run}
                if filed_meta.get("iteration") is None and blocked_iteration is not None:
                    filed_meta["iteration"] = blocked_iteration
                await request.app.state.store.save(
                    action_id, canonical_req, blocked_resp,
                    status_code=status,
                    error_detail=f"blocked: {reason}", **filed_meta,
                )
                await broadcaster.broadcast({
                    "type": "call",
                    "action_id": action_id,
                    "session_id": meta.get("session_id"),
                    "status_code": status,
                    "budget_warning": False,
                    "run_id": filed_run,
                    "iteration": filed_meta.get("iteration"),
                    "model_id": canonical_req.model_id,
                    "provider": canonical_req.provider,
                    "cost_usd": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "latency_ms": 0,
                    "blocked": True,
                    "error": False,
                    "flags": [],
                })
            except Exception:
                _record_capture_drop(request.app, action_id)
            return JSONResponse(
                {"error": {"type": error_type, "message": reason}},
                status_code=status, headers=headers or {},
            )

        # ── Guardrails ───────────────────────────────────────────────────────
        # Secrets are swapped for stand-ins before anything else reads the
        # call: what is judged, routed, sent and recorded is the same body.
        # The managed endpoint has checks of its own.
        restorer = None
        if (shield.active and not is_llm_path and request.method == "POST"
                and (body_bytes.lstrip()[:1] in (b"{", b"[") or "content-encoding" in request.headers)):
            # Calls the ledger has no record shape for, such as batches and embeddings, carry secrets too.
            try:
                other = json.loads(body_bytes)
                safe_body, stand_ins = shield.outgoing(other)
            except (ValueError, RecursionError):
                return JSONResponse({"error": {"type": "invalid_request", "message":
                                     "The guardrails cannot read this body, so it was not sent. "
                                     "Send JSON that is not compressed."}}, status_code=400)
            except Blocked as reason:
                await _audit(None, request, "guardrail", team_name, f"/{path} refused · {reason}", actor_source="ingest")
                return JSONResponse({"error": {"type": "policy_denied", "message": reason.message}}, status_code=403)
            if safe_body is not other:
                await _audit(None, request, "guardrail", team_name, " ".join(
                    [f"/{path} · masked", *sorted(stand_ins)[:20]]), actor_source="ingest")
                body_bytes = json.dumps(safe_body, separators=(",", ":")).encode()
                restorer = Restorer(stand_ins) if shield.restore else None
        if is_llm_path and not managed and shield.active:
            try:
                safe_body, stand_ins = shield.outgoing(body_json)
            except Blocked as reason:
                body_json = shield.masked(body_json)
                await _audit(None, request, "guardrail", team_name, f"model call refused · {reason}",
                             actor_source="ingest")
                return await _file_refusal("policy_denied", reason.message, status=403)
            fresh = shield.news(meta.get("session_id"), stand_ins)
            if fresh:
                await _audit(None, request, "guardrail", team_name, " ".join(
                    ["model call ·", "masked" if safe_body is not body_json else "would mask", *sorted(fresh)[:20]]),
                    actor_source="ingest")
            if safe_body is not body_json:
                body_json = safe_body
                body_bytes = json.dumps(body_json, separators=(",", ":")).encode()
            if shield.restore and shield.mode == "enforce" and shield.sensitive == "mask":
                # Where the provider keeps the conversation, earlier stand-ins are not in this request.
                caller = [team_name, *(request.headers.get(h, "") for h in (
                    "authorization", "x-api-key", "api-key", "x-agenticledger-ingest-key"))]
                thread = body_json.get("conversation")
                thread = thread.get("id") if isinstance(thread, dict) else thread
                known = {**shield.conversation(caller, body_json.get("previous_response_id")),
                         **shield.conversation(caller, thread), **stand_ins}
                if known:
                    shield.conversation(caller, thread, known)
                    restorer = Restorer(known, functools.partial(shield.conversation, caller))

        # ── Stop all calls ───────────────────────────────────────────────────
        # The fleet-wide emergency stop: while engaged, every LLM call is
        # refused at the wall, recorded, and answered with who stopped it
        # and how to lift it. count_tokens stays free: it costs nothing.
        stop_generation = request.app.state.stop_generation
        if is_llm_path and not is_count_tokens and request.app.state.calls_stopped:
            return await _file_refusal(
                "calls_stopped", _stop_message(request.app.state.calls_stopped))
        # Stop means stop. A POST the ledger does not recognise as a model
        # call (embeddings, images, another provider's own format) may still
        # reach a model, so it does not go out either. There is no record
        # shape for it: the answer says why. Reads (GET) and count_tokens
        # stay open.
        if (request.method == "POST" and not is_llm_path and kind not in _COUNT_TOKENS_PATHS
                and request.app.state.calls_stopped):
            _count_refusal(request.app, "calls_stopped")
            return JSONResponse({"error": {"type": "calls_stopped", "message":
                                 _stop_message(request.app.state.calls_stopped)}}, status_code=429)

        # ── Allow and deny lists ─────────────────────────────────────────────
        # The fleet's lists, then the team card's: a card can only narrow.
        # Judged on the model and provider the proxy resolved for this call,
        # before any quota is spent on it. 403, not 429: a denied model
        # will not be allowed by waiting, and agents accept a final answer
        # without retry storms.
        if (is_llm_path and not is_count_tokens
                and (card_policy is not None or not _fleet_policy.empty())):
            _judged = None
            with suppress(Exception):
                _judged = normalize_request(body_json, path)
            if _judged is None:
                return await _file_refusal("policy_denied", "Could not check model policy.", status=400)
            providers_to_check = pool.rule["providers"].values() if managed else [_judged.provider]
            list_error = next((error for provider in providers_to_check if
                               (error := check_policies(_judged.model_id, provider, _fleet_policy, card_policy))), None)
            if list_error:
                return await _file_refusal(
                    refusal_type(list_error), list_error, status=403)

        # ── Rate limit check ─────────────────────────────────────────────────
        # Local checks fail open. A tenant must retain its limit through a handoff.
        # count_tokens is free — it neither consumes quota nor gets blocked.
        if is_llm_path and not is_count_tokens:
            try:
                dimensions = (meta.get("session_id"), meta.get("agent_name"), meta.get("user_id"))
                if leader or distributed:
                    rate_error = await _rate_limiter.check_shared(request.app.state.store._pool, *dimensions)
                else:
                    rate_error = _rate_limiter.check(*dimensions)
            except Exception:
                if leader or distributed:
                    return await _file_refusal("rate_unavailable", "Shared rate limit unavailable.", status=503)
                logger.warning("Rate limiter check failed — allowing call through", exc_info=True)
                rate_error = None
            if rate_error:
                # Sliding 60s window — a retry after it genuinely can succeed.
                return await _file_refusal(
                    "rate_limit_exceeded", rate_error, status=429,
                    headers={"Retry-After": "60"})

        # ── Loop circuit breaker ─────────────────────────────────────────────
        # Only in block mode: warn mode surfaces flags via alerts/dashboard,
        # and detection state comes from already-captured calls (cheap lookup).
        if is_llm_path and _loop_action == "block":
            loop_error = _loop_tracker.check_block(meta.get("session_id"))
            if loop_error:
                _sid = meta.get("session_id") or "-"
                return await _file_refusal(
                    "loop_detected",
                    f"{loop_error}. Lift it from the session in the dashboard or "
                    f"DELETE /api/sessions/{_sid}/loop-block",
                    status=429, headers={"Retry-After": "60"})

        route = universal.plan(pool) if managed else (gateway.plan(kind, body_json, len(body_bytes))
                 if gateway.pools else None)
        if route:
            # Every possible dispatch is governed, including a retry after a 429.
            for target in route.models:
                provider = pool.rule["providers"][target] if managed else route.pool.rule["provider"]
                error = check_policies(target, provider, _fleet_policy, card_policy)
                if error:
                    return await _file_refusal(refusal_type(error), error, status=403)

        # ── Operator kill switch ─────────────────────────────────────────────
        # A stopped run's calls are refused before they cost anything. Same
        # semantics as the budget wall: captured with a "blocked:" detail
        # (amber in the dashboard, never counted as an agent error).
        # Inferred runs carry no id in the request, so when anything is
        # stopped, resolve through the loop tracker's live state (session
        # continuity, or the fresh-context run signature the next iteration
        # of an organic loop arrives with). Same grouping capture applies,
        # read-only. (#74)
        #
        # #124 admission reservation: one estimate for this call, held
        # against every wall it passes (run ceiling, then each budget) and
        # released when its real cost is recorded. Estimated only when a
        # wall exists, so the hot path pays nothing otherwise.
        reservation: Optional[Reservation] = None
        unpriced_error: Optional[str] = None
        _any_budget = (budget_session is not None or budget_agent is not None
                       or budget_daily is not None or budget_user is not None
                       or team_budget is not None)
        if (is_llm_path and not is_count_tokens
                and (_any_budget or governance.shared or request.app.state.run_ceilings)):
            _estimate: Optional[float] = None
            unpriced = None
            if route:
                # One request can settle on any of these models. Reserve the highest estimate.
                for target in route.models:
                    cost = None
                    with suppress(Exception):
                        cost = estimate_call_cost(normalize_request(dict(body_json, model=target), path))
                    if cost is None:
                        unpriced = target
                    else:
                        _estimate = max(_estimate or 0.0, cost)
            else:
                with suppress(Exception):
                    _estimate = estimate_call_cost(normalize_request(body_json, path))
            if (_estimate is None or unpriced) and _budget_unpriced == "refuse":
                _model = str(unpriced or body_json.get("model") or "?").replace("\n", " ")[:120]
                unpriced_error = (
                    f"model '{_model}' has no price in the packs, so it cannot be "
                    "counted against a budget, and AGENTICLEDGER_BUDGET_UNPRICED is "
                    "refuse. Add a rate with AGENTICLEDGER_PRICING, or set allow.")
            reservation = Reservation(_reservations, max(_estimate or 0.0, 0.0))
            admission.callback(reservation.release)
        _stopped_run = meta.get("run_id")
        if (_stopped_run is None and is_llm_path and not is_count_tokens
                and (request.app.state.stopped_runs
                     or governance.shared or request.app.state.run_ceilings)):
            with suppress(Exception):
                _stopped_run = _attribution.resolve(
                    meta, normalize_request(body_json, path)).run_id
        reason = None
        if is_llm_path and not is_count_tokens and _stopped_run:
            if _stopped_run in request.app.state.stopped_runs:
                reason = (f"calls under run '{_stopped_run}' are blocked by the "
                          "operator; allow them again from the dashboard")
            elif not governance.shared and _stopped_run in request.app.state.run_ceilings:
                # The bill, before the bill: the run's own ceiling refuses
                # the call while it would still cost nothing.
                if unpriced_error:
                    return await _file_refusal("budget_exceeded", unpriced_error, run_id=_stopped_run)
                _spent = await _run_spent(request.app, _stopped_run)
                _ceiling = request.app.state.run_ceilings.get(_stopped_run)
                # Recorded spend plus what other in-flight calls hold; the
                # compare and the take are one synchronous step (#124).
                if _ceiling and _spent is None:
                    return await _file_refusal("budget_unavailable", "Run spend unavailable.",
                                               status=503, run_id=_stopped_run)
                _run_key = ("run", _stopped_run)
                if _ceiling and _spent + _reservations.held(_run_key) >= _ceiling:
                    _note = await _estimate_note(request.app.state.store, 0.0, "run", _stopped_run, digits=2)
                    reason = (f"run '{_stopped_run}' reached its cost ceiling "
                              f"(${_spent:.2f} of ${_ceiling:.2f}{_note}); raise or "
                              "clear the ceiling from the dashboard")
                elif _ceiling and reservation is not None:
                    _reservations.take(reservation, _run_key)
        if reason:
            # Filed under the stopped run even when the id was inferred, so
            # the amber trail lands where the operator is looking.
            return await _file_refusal(
                "run_ceiling_reached" if "cost ceiling" in reason else "run_stopped",
                reason, run_id=_stopped_run)

        async def _refuse_configured(message: str) -> JSONResponse:
            """A pre-forward refusal leaves a record (#115). Three refused
            calls once produced an EMPTY dashboard — the worst kind of
            nothing. Same rail as upstream_unreachable (#106): normalized
            request, 502 with the reason, zero cost; attribution and the
            live feed come with the standard capture pipeline, so a run of
            pure refusals still shows its tile."""
            with suppress(Exception):
                canonical_req = normalize_request(body_json, path)
                await _capture(_CaptureJob(
                    action_id, canonical_req, _empty_response(0),
                    502, f"upstream_not_configured: {message}"[:300], meta, None,
                ))
            return JSONResponse(
                {"error": {"type": "upstream_not_configured", "message": message}},
                status_code=502,
            )

        # Azure OpenAI has no default host: its upstream is the user's own
        # resource. Under zero-config routing we would forward to
        # api.openai.com and hand back a baffling 404, so refuse with the fix.
        _gateway = getattr(request.app.state, "client_bedrock_gateway", None)
        if (is_llm_path and _is_bedrock(path) and _gateway is None and bedrock_entitled
                and getattr(request.app.state, "bedrock_signer", None) is None):
            _retry_bedrock_signer(request.app)
        if (not bedrock_entitled
                and getattr(request.app.state, "bedrock_signer", None) is not None):
            return _bedrock_not_lent
        if (is_llm_path and _is_bedrock(path) and _gateway is None
                and getattr(request.app.state, "bedrock_signer", None) is None):
            return await _refuse_configured(
                BedrockSigner.why_unavailable()
                + "; or, if your agent reaches Bedrock through a company gateway that "
                "does its own authentication, set AGENTICLEDGER_BEDROCK_GATEWAY_URL to "
                "that gateway and the ledger forwards each call as sent")
        if is_llm_path and upstream_auto and providers.for_path(path).name == "azure-openai":
            return await _refuse_configured(
                "Azure OpenAI calls need an explicit upstream: set "
                "proxy.upstream_url to your resource, e.g. "
                "https://<resource>.openai.azure.com, then restart "
                "the ledger.")

        # ── Budget check ─────────────────────────────────────────────────────
        # A blocking budget requires a verified spend read before dispatch.
        _budget_warning: Optional[str] = None  # set in warn mode; carried into actual save
        if is_llm_path and not is_count_tokens and _any_budget and not governance.shared:
            if unpriced_error:
                # Policy, not arithmetic: refused (or warned) like a breach.
                release_reservation(reservation)
                budget_error, budget_retry_after = unpriced_error, None
            else:
                try:
                    budget_error, budget_retry_after = await _check_budgets(
                        request.app.state.store, meta,
                        budget_session, budget_agent, budget_daily, budget_user,
                        budget_team=(team_name, team_budget)
                        if team_name and team_budget is not None else None,
                        reservation=reservation,
                    )
                except Exception:
                    logger.warning("Budget check failed", exc_info=True)
                    if budget_action != "warn":
                        return await _file_refusal("budget_unavailable", "Budget check unavailable.", status=503)
                    budget_error, budget_retry_after = "Budget check unavailable.", None
            if budget_error:
                should_block = budget_action in ("block", "both")
                should_warn  = budget_action in ("warn",  "both")
                if should_block:
                    _count_refusal(request.app, "budget_exceeded")
                    _notify_blocked("budget_exceeded", budget_error, meta.get("run_id"),
                                    meta.get("session_id"))
                    # Save blocked call with empty response, then reject
                    try:
                        canonical_req = normalize_request(body_json, path)
                        blocked_resp = _refusal_response()
                        apply_capture_policy(canonical_req, blocked_resp, _capture_level, _redactor)
                        # "blocked:" prefix (like "partial:") marks this as the
                        # ledger's own refusal, not an upstream failure — so
                        # reports can count walls separately from breakage.
                        await request.app.state.store.save(
                            action_id, canonical_req, blocked_resp,
                            status_code=budget_status,
                            error_detail=f"blocked: {budget_error}", **meta,
                        )
                        await broadcaster.broadcast({
                            "type": "call",
                            "action_id": action_id,
                            "session_id": meta.get("session_id"),
                            "status_code": budget_status,
                            "budget_warning": False,
                        })
                    except Exception:
                        _record_capture_drop(request.app, action_id)
                    # A budget exceedance is not transient: tell well-behaved
                    # clients when retrying could actually succeed (daily
                    # windows reset at UTC midnight; session budgets never do).
                    headers = ({"Retry-After": str(budget_retry_after)}
                               if budget_retry_after else {})
                    return JSONResponse(
                        {"error": {"type": "budget_exceeded", "message": budget_error}},
                        status_code=budget_status,
                        headers=headers,
                    )
                if should_warn:
                    # Let call through; tag the actual response on save
                    _budget_warning = budget_error
                    with suppress(Exception):
                        await _notifier.send({
                            "type": "budget_exceeded",
                            "message": budget_error,
                            "action_id": action_id,
                            "session_id": meta.get("session_id"),
                            "run_id": meta.get("run_id"),
                            "agent_name": meta.get("agent_name"),
                        }, key=f"budget_exceeded:{budget_error[:80]}", dedupe_seconds=600)

        if is_llm_path and not is_count_tokens:
            if governance.shared:
                limits = [(kind, ref, cap) for kind, ref, cap in (
                    ("session", meta.get("session_id"), budget_session),
                    ("agent", meta.get("agent_name"), budget_agent),
                    ("user", meta.get("user_id"), budget_user),
                    ("team", team_name, team_budget),
                    ("daily", "*", budget_daily),
                ) if ref and cap is not None]
                if _stopped_run:
                    limits.append(("run", _stopped_run, None))
                if limits:
                    failed = await governance.reserve(request.app.state.store, limits, action_id, reservation,
                                                      _estimate is None or unpriced)
                    if failed == "unavailable":
                        return await _file_refusal("budget_unavailable", "Shared budget unavailable.", status=503)
                    if failed:
                        await _audit(None, request, "shared_budget_block", failed, actor_source="ingest")
                        return await _file_refusal(
                            "run_ceiling_reached" if failed == "run" else "budget_exceeded",
                            f"Shared {failed} budget has insufficient room or a model lacks a price.",
                            status=budget_status)
            if governance.rules or APPROVAL_HEADER in request.headers:
                blocked = await governance.gate(request, body_json, path, meta, route, _audit, _file_refusal)
                if blocked is not None:
                    return blocked

        forward_headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in ("host", "content-length", "transfer-encoding",
                                 "accept-encoding")
            and k.lower() not in _AL_HEADERS
        }
        # The proxy owns encoding negotiation (#101). It decodes upstream
        # bodies before capture and strips content-encoding on the way
        # back, so it must only ever ask for encodings it can decode.
        # Clients advertise br/zstd; without the optional decoders that
        # produced silent binary garbage on non-streaming responses.
        forward_headers["accept-encoding"] = "gzip, deflate"

        def stopped():
            state = request.app.state
            return (state.calls_stopped or state.stop_generation != stop_generation
                    or (_stopped_run and _stopped_run in state.stopped_runs))

        if is_llm_path and not is_count_tokens and stopped():
            return await _file_refusal("calls_stopped", "Dispatch stopped by operator.")
        if route:
            route.pool.stats["requests"] += 1

        if is_streaming:
            response = await _streaming_proxy(
                request, path, body_bytes, body_json, forward_headers, action_id,
                meta, _capture, _budget_warning, reservation, route, stopped, relay_max_bytes, restorer,
            )
            if route:
                response.headers.update(route.headers())
            admission.pop_all()
            return response

        start = time.monotonic()
        client = _upstream_client(request.app, path)
        query = dict(request.query_params)
        if not managed:
            forward_headers = _outbound_headers(request.app, client, path, request.method,
                                                forward_headers, body_bytes, query)
        output_blocked = None

        async def still_allowed():
            store = request.app.state.store
            current = await store.get_token_by_hash(hash_token(supplied_ingest))
            if not current or not _token_is_valid(current) or current["role"] != ROLE_INGEST:
                raise HTTPException(403, "Virtual key no longer available.")
            if stopped() or (distributed and ((await store.get_labels("fleet")).get("stop")
                             or (_stopped_run and _stopped_run in await store.get_labels("stopped")))):
                raise HTTPException(403, "Operator stop active.")

        lookup = None
        if (route and route.pool.active and route.pool.rule.get("semantic_cache") and gateway.allow_cache
                and kind == "v1/chat/completions"):
            lookup = await gateway.cache.lookup(request, body_json, route)
            if stopped():
                return await _file_refusal("calls_stopped", "Gateway dispatch stopped by operator.")
        try:
            if lookup and lookup.answer:
                body_json["model"] = route.model
                upstream_resp = cached_response(route.model, lookup.answer)
            elif managed:
                upstream_resp, output_blocked = await universal.send(
                    route, body_json, action_id, still_allowed, incident)
            elif route:
                upstream_resp, _ = await route.send(
                    client, _upstream_path(client, path), body_json, forward_headers, query, stopped)
                if lookup and route.attempts == 1:
                    gateway.cache.remember(lookup, upstream_resp)
            else:
                upstream_resp = await client.request(
                    method=request.method,
                    url=_upstream_path(client, path),
                    content=body_bytes,
                    headers=forward_headers,
                    params=query,
                )
        except httpx.TransportError as exc:
            response = await _upstream_unreachable(
                request, path, body_json, action_id, meta, _capture,
                _budget_warning, exc, (time.monotonic() - start) * 1000,
                is_llm_call, reservation)
            if route:
                response.headers.update(route.headers())
            admission.pop_all()
            return response
        latency_ms = (time.monotonic() - start) * 1000

        if is_llm_call:
            try:
                canonical_req = normalize_request(body_json, path)
                if managed:
                    canonical_req.provider = pool.rule["providers"][route.model]
                status_code = upstream_resp.status_code
                if status_code == 200:
                    canonical_resp = normalize_response(
                        upstream_resp.json(), latency_ms, canonical_req.model_id
                    )
                    error_detail = f"budget_warning: {_budget_warning}" if _budget_warning else None
                else:
                    canonical_resp = _empty_response(latency_ms)
                    error_detail = _classify_failure(
                        status_code, body_json,
                        _extract_error(upstream_resp, f"{request.method} /{path}"))
                    # Hint from the CONFIGURED upstream, not the client's
                    # address; in auto mode the destination matches the knock
                    # by construction, so there is nothing to hint about.
                    mismatch = "" if upstream_auto else wire_format_mismatch(path, upstream_url)
                    if mismatch:
                        error_detail = f"{error_detail} — {mismatch}"
                        _warn_wire_mismatch(mismatch)
                await _capture(_CaptureJob(
                    action_id, canonical_req, canonical_resp,
                    # The provider completed and billed the call. Its usage must count against
                    # every budget even when the gateway withholds the answer from the caller.
                    status_code, "output withheld by gateway" if output_blocked else error_detail, meta, _budget_warning,
                    reservation=reservation, completed=True,
                ))
                admission.pop_all()
            except Exception:
                _record_capture_drop(request.app, action_id)
                release_reservation(reservation)
        else:
            release_reservation(reservation)

        if output_blocked:
            error = ({"type": "policy_denied", "message": "Output failed gateway checks."}
                     if output_blocked == 403 else
                     {"type": "upstream_error", "message": "The provider's answer could not be used, for example "
                      "a tool call cut off by max_tokens. It was billed and is in the ledger."}
                     if output_blocked == 502 else
                     {"type": "gateway_unavailable", "message": "Output withheld. Check the ledger before retrying."})
            return JSONResponse({"error": error}, status_code=output_blocked,
                                headers={**route.headers(), "x-agenticledger-action-id": action_id})
        if streamed and upstream_resp.status_code == 200:
            return Response(managed_events(upstream_resp.json(), streamed["usage"]), media_type="text/event-stream",
                            headers={**route.headers(), "x-agenticledger-action-id": action_id,
                                     "cache-control": "no-store"})
        return Response(
            content=restorer.body(upstream_resp.content) if restorer else upstream_resp.content,
            status_code=upstream_resp.status_code,
            # An answer with its values put back has a length of its own.
            headers={**{k: v for k, v in _response_headers(upstream_resp.headers, action_id, meta).items()
                        if not (restorer and k.lower() == "content-length")},
                     **(route.headers() if route else {})},
            media_type=upstream_resp.headers.get("content-type"),
        )

    return app


def _silence_hint(app) -> str:
    waited = upstream_timeout_text(getattr(app.state, "upstream_timeout", DEFAULT_UPSTREAM_TIMEOUT))
    return (f"The server sent nothing for {waited} seconds. If this model thinks "
            f"for longer, raise the upstream timeout (Settings, or "
            f"AGENTICLEDGER_UPSTREAM_TIMEOUT) and restart")


async def _upstream_unreachable(
    request: Request,
    path: str,
    body_json: dict,
    action_id: str,
    meta: dict,
    capture,
    budget_warning: Optional[str],
    exc: Exception,
    latency_ms: float,
    is_llm_call: bool,
    reservation: Optional[Reservation] = None,
) -> JSONResponse:
    """The upstream never answered (connection refused, DNS, TLS, timeout).
    The flight recorder records the attempt (#106): a 502 capture with the
    failure named, and the same story to the agent — never a bare 500 with
    no record."""
    reason = f": {exc}" if str(exc).strip() else ""
    detail = (f"upstream_unreachable: {type(exc).__name__} on "
              f"{request.method} /{path}{reason}")[:300]
    if isinstance(exc, httpx.ReadTimeout):
        detail = f"{detail}. {_silence_hint(request.app)}"
    handed_off = False
    if is_llm_call:
        with suppress(Exception):
            canonical_req = normalize_request(body_json, path)
            handed_off = True
            await capture(_CaptureJob(
                action_id, canonical_req, _empty_response(latency_ms),
                502, detail, meta, budget_warning, reservation=reservation,
            ))
    if not handed_off:
        # Nothing was spent and nothing will be recorded: give the room back.
        release_reservation(reservation)
    # The client gets the failure CLASS only — exception text can embed
    # internal hosts/paths (CodeQL 36); the full detail lives in the
    # ledger record, which is the operator's own data.
    return JSONResponse(
        {"error": {
            "type": "upstream_unreachable",
            "message": (f"the ledger could not reach the upstream "
                        f"({type(exc).__name__}); the full detail is in "
                        f"the ledger record for this call"),
        }},
        status_code=502,
        headers=({"x-agenticledger-action-id": action_id} if is_llm_call else {}),
    )


async def _streaming_proxy(
    request: Request,
    path: str,
    body_bytes: bytes,
    body_json: dict,
    forward_headers: dict,
    action_id: str,
    meta: dict,
    capture,
    budget_warning: Optional[str] = None,
    reservation: Optional[Reservation] = None,
    route=None,
    stopped=None,
    relay_max_bytes=32 * 1024 * 1024,
    restorer=None,
) -> Response:
    client: httpx.AsyncClient = _upstream_client(request.app, path)
    query = dict(request.query_params)
    state = request.app.state
    # A streamed chat completion reports usage only when asked. Ask when the
    # client left the choice open. A server that turns the option down is an
    # integration mismatch: its answer is relayed as it is, the record says
    # why, and `stream_usage = off` sends every request as written.
    sent_json = body_json
    if (state.stream_usage != "off" and (f"/{path}".rstrip("/").endswith("/chat/completions") or _call_path(path) == "v1/completions")
            and providers.for_path(path).wire in ("openai-chat", "azure-openai")):
        sent_json = with_stream_usage(body_json)
    asked = sent_json is not body_json
    sent_bytes = json.dumps(sent_json, separators=(",", ":")).encode() if asked else body_bytes

    start = time.monotonic()
    try:
        headers = _outbound_headers(request.app, client, path, request.method,
                                    forward_headers, sent_bytes, query)
        if route:
            upstream, stream_ctx = await route.send(
                client, _upstream_path(client, path), sent_json, headers, query, stopped, stream=True)
        else:
            stream_ctx = client.stream(
                method=request.method, url=_upstream_path(client, path),
                content=sent_bytes, headers=headers, params=query,
            )
            upstream = await stream_ctx.__aenter__()
    except httpx.TransportError as exc:
        return await _upstream_unreachable(
            request, path, sent_json, action_id, meta, capture,
            budget_warning, exc, (time.monotonic() - start) * 1000, True,
            reservation)
    # The client did not ask for the usage event, so it is captured for the
    # ledger and kept out of the relayed stream.
    content_type = upstream.headers.get("content-type")
    usage_filter = (UsageChunkFilter() if asked and state.stream_usage == "on"
                    and upstream.status_code == 200
                    and (not content_type or "text/event-stream" in content_type.lower()) else None)

    canonical_req: Optional[CanonicalRequest] = None
    try:
        canonical_req = normalize_request(sent_json, path)
    except Exception:
        canonical_req = None

    def _build_job(raw: Optional[bytearray], completed: bool, stalled: bool = False) -> _CaptureJob:
        latency_ms = (time.monotonic() - start) * 1000
        if raw is None:
            # The answer outgrew the capture limit and was not kept, so its
            # size is unknown. The reservation is the only bound there is.
            return _CaptureJob(
                action_id, canonical_req, _empty_response(latency_ms), upstream.status_code,
                "partial: stream exceeded the relay capture limit", meta, budget_warning, reservation,
                budget_estimate_usd=(reservation.amount or None)
                if reservation is not None and upstream.status_code == 200 else None)
        raw = bytes(raw)
        if upstream.status_code == 200:
            canonical_resp = reconstruct_from_sse(raw, latency_ms, canonical_req.model_id, path=path)
            parts: list[str] = []
            if budget_warning:
                parts.append(f"budget_warning: {budget_warning}")
            stream_err = detect_stream_error(raw, path=path)
            if stream_err:
                parts.append(f"stream_error: {stream_err}")
            if stalled:
                parts.append(f"partial: the server went silent mid-stream and the ledger "
                             f"closed the call. {_silence_hint(request.app)}")
            elif not completed:
                parts.append("partial: client disconnected before stream completed")
            return _CaptureJob(
                action_id, canonical_req, canonical_resp, 200,
                "; ".join(parts) or None, meta, budget_warning,
                reservation=reservation, completed=completed and not stream_err,
            )
        # Same promise on the streaming path: name the status and the
        # endpoint even when the error body is empty.
        body_text = raw.decode("utf-8", errors="replace").strip()[:300]
        head = f"upstream {upstream.status_code} on {request.method} /{path}"
        detail = f"{head}: {body_text}" if body_text else f"{head} (no error body)"
        detail = _classify_failure(upstream.status_code, body_json, detail)
        if (asked and not body_json.get("stream_options")
                and upstream.status_code not in _NOT_ABOUT_THE_OPTION and _names_usage_option(raw)):
            detail = f"{detail}. {USAGE_OPTION_REFUSED_HINT}"
        mismatch = wire_format_mismatch(path, str(client.base_url))
        if mismatch:
            detail = f"{detail} — {mismatch}"
            _warn_wire_mismatch(mismatch)
        return _CaptureJob(
            action_id, canonical_req, _empty_response(latency_ms),
            upstream.status_code, detail, meta, budget_warning,
            reservation=reservation,
        )

    async def generator() -> AsyncIterator[bytes]:
        buffer = bytearray() if canonical_req is not None else None
        captured = False
        stalled = False
        try:
            async for chunk in upstream.aiter_bytes():
                if buffer is not None:
                    if len(buffer) + len(chunk) > relay_max_bytes:
                        # Keep streaming to the client. Never reconstruct a
                        # truncated response as a successful billable result.
                        buffer = None
                        request.app.state.capture_truncated += 1
                    else:
                        buffer.extend(chunk)
                if usage_filter is not None:
                    chunk = usage_filter.feed(chunk)
                if restorer is not None:
                    chunk = restorer.feed(chunk)
                if chunk:
                    yield chunk
            if usage_filter is not None:
                rest = usage_filter.flush()
                if rest and restorer is not None:
                    rest = restorer.feed(rest)
                if rest:
                    yield rest
            if restorer is not None:
                rest = restorer.flush()
                if rest:
                    yield rest

            # Normal completion: capture inline, so the record exists by the
            # time the client sees the stream end. Errored upstreams (non-200)
            # are captured too, with the buffered error body as detail.
            if canonical_req is not None:
                captured = True
                try:
                    job = _build_job(buffer, completed=True)
                    await asyncio.shield(_spawn_capture(request.app, capture, job, action_id))
                except Exception:
                    _record_capture_drop(request.app, action_id)
                    release_reservation(reservation)
            else:
                # Un-normalizable request: never captured, so never recorded.
                release_reservation(reservation)
        except httpx.ReadTimeout:
            # The server stopped sending partway. The client's connection is
            # cut, since the 200 is already out; the record says why.
            stalled = True
            raise
        finally:
            # Abnormal teardown — client disconnect or cancellation — means the
            # inline capture above never ran. Schedule it on a task instead of
            # awaiting: an await here can be interrupted by the very
            # cancellation that tore the stream down, losing the record.
            if canonical_req is not None and not captured:
                try:
                    # A client that hangs up right after the closing event
                    # got the whole answer, even if the upstream had not
                    # closed its side yet.
                    whole = (buffer is not None and upstream.status_code == 200
                             and stream_finished(buffer))
                    _spawn_capture(
                        request.app, capture,
                        _build_job(buffer, completed=whole and not stalled, stalled=stalled), action_id,
                    )
                except Exception:
                    _record_capture_drop(request.app, action_id)
                    release_reservation(reservation)
            elif canonical_req is None:
                release_reservation(reservation)
            await stream_ctx.__aexit__(None, None, None)

    headers = _response_headers(upstream.headers, action_id, meta)
    if restorer is not None and "event-stream" not in (content_type or "event-stream").lower() and (
            "json" not in (content_type or "").lower()):
        restorer = None     # a binary stream (Bedrock's) is passed on as it is
    if usage_filter is not None or restorer is not None:
        # The relayed body can be shorter than the upstream's.
        headers = {k: v for k, v in headers.items() if k.lower() != "content-length"}
    return StreamingResponse(
        generator(),
        status_code=upstream.status_code,
        headers=headers,
        media_type=upstream.headers.get("content-type"),
    )


def _names_usage_option(body: bytes) -> bool:
    text = body[:4096].lower()
    return b"stream_options" in text or b"include_usage" in text


# Credentials and rate limits are decided before a server reads the request
# fields, so an answer of that kind that happens to echo the request is not
# about the option.
_NOT_ABOUT_THE_OPTION = frozenset({401, 407, 429, 503, 529})


def _seconds_to_utc_midnight() -> int:
    """When daily budget windows reset — the honest Retry-After value."""
    now = datetime.datetime.now(datetime.timezone.utc)
    tomorrow = (now + datetime.timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


async def _check_budgets(
    store: Store,
    meta: dict,
    budget_session: Optional[float],
    budget_agent: Optional[float],
    budget_daily: Optional[float],
    budget_user: Optional[float] = None,
    budget_team: Optional[tuple[str, float]] = None,
    reservation: Optional[Reservation] = None,
) -> tuple[Optional[str], Optional[int]]:
    """(error message, Retry-After seconds) if a budget is exceeded, else
    (None, None). Daily windows carry the seconds until UTC midnight;
    session budgets never reset, so they carry no Retry-After.

    #124: each wall compares recorded spend plus what other in-flight calls
    hold, then takes this call's reservation in the same synchronous step,
    so two concurrent callers cannot both pass the same remaining room. A
    refusal at any wall gives back everything taken so far.
    """
    session_id = meta.get("session_id")
    agent_name = meta.get("agent_name")
    user_id = meta.get("user_id")
    ledger = reservation.ledger if reservation is not None else None

    async def _recorded(key, lookup, *args):
        if ledger is None:
            return await lookup(*args)
        return await ledger.read_spend(key, lookup, *args)

    def _held(key) -> float:
        return ledger.held(key) if ledger is not None else 0.0

    def _take(key) -> None:
        if reservation is not None:
            ledger.take(reservation, key)

    def _refused(message: str, retry_after: Optional[int]):
        release_reservation(reservation)
        return message, retry_after

    if budget_session is not None and session_id:
        key = ("session", session_id)
        spent = await _recorded(key, store.get_session_cost, session_id)
        if spent + _held(key) >= budget_session:
            return _refused(
                f"Session budget of ${budget_session:.4f} exceeded "
                f"(current spend: ${spent:.4f}{await _estimate_note(store, 0.0, 'session', session_id)}). "
                f"Session: {session_id}",
                None,
            )
        _take(key)

    if budget_agent is not None and agent_name:
        since = _today_start_ts()
        key = ("agent", agent_name)
        spent = await _recorded(key, store.get_agent_cost, agent_name, since)
        if spent + _held(key) >= budget_agent:
            return _refused(
                f"Agent daily budget of ${budget_agent:.4f} exceeded "
                f"(current spend: ${spent:.4f}{await _estimate_note(store, since, 'agent', agent_name)}). "
                f"Agent: {agent_name}",
                _seconds_to_utc_midnight(),
            )
        _take(key)

    if budget_user is not None and user_id:
        since = _today_start_ts()
        key = ("user", user_id)
        spent = await _recorded(key, store.get_user_cost, user_id, since)
        if spent + _held(key) >= budget_user:
            return _refused(
                f"User daily budget of ${budget_user:.4f} exceeded "
                f"(current spend: ${spent:.4f}{await _estimate_note(store, since, 'user', user_id)}). "
                f"User: {user_id}",
                _seconds_to_utc_midnight(),
            )
        _take(key)

    if budget_team is not None:
        team, cap = budget_team
        since = _today_start_ts()
        key = ("team", team)
        spent = await _recorded(key, store.get_team_cost, team, since)
        if spent + _held(key) >= cap:
            return _refused(
                f"Team daily budget of ${cap:.4f} exceeded "
                f"(current spend: ${spent:.4f}{await _estimate_note(store, since, 'team', team)}). "
                f"Team: {team}",
                _seconds_to_utc_midnight(),
            )
        _take(key)

    if budget_daily is not None:
        since = _today_start_ts()
        key = ("daily", "*")
        spent = await _recorded(key, store.get_period_cost, since)
        if spent + _held(key) >= budget_daily:
            return _refused(
                f"Daily budget of ${budget_daily:.4f} exceeded "
                f"(current spend: ${spent:.4f}{await _estimate_note(store, since)}).",
                _seconds_to_utc_midnight(),
            )
        _take(key)

    return None, None


async def _estimate_note(store: Store, since_ts: float, kind: Optional[str] = None,
                         ref: Optional[str] = None, digits: int = 4) -> str:
    """Words for a spend figure that includes estimates, or nothing. Spend
    counts a call with no reported usage at its estimate, and a message
    that quotes the figure says how much of it that is, with the same
    number of decimals as the figure."""
    with suppress(Exception):
        estimated = await store.get_estimated_cost(since_ts, kind, ref)
        if estimated > 0:
            return f", includes estimate ${estimated:.{digits}f}"
    return ""


def _today_start_ts() -> float:
    today = datetime.datetime.now(tz=datetime.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return today.timestamp()


def _refusal_response() -> CanonicalResponse:
    response = _empty_response(0)
    response.cost_usd = 0.0
    response.stop_reason = "blocked"
    return response


def _empty_response(latency_ms: float) -> CanonicalResponse:
    return CanonicalResponse(
        content=None, tool_calls=None, stop_reason=None,
        tokens_in=None, tokens_out=None, latency_ms=latency_ms,
    )


_WIRE_FORMATS = (
    ("anthropic", ("v1/messages", "v1/complete")),
    ("openai", ("v1/chat/completions", "v1/completions", "v1/responses",
                "v1/embeddings")),
)


def _wire_format(path: str) -> str:
    """Which provider dialect a request path speaks ("" when unknown)."""
    p = _call_path(path.lstrip("/").lower())
    return next((name for name, prefixes in _WIRE_FORMATS
                 if any(p.startswith(pre) for pre in prefixes)), "")


def _upstream_path(client: httpx.AsyncClient, path: str) -> str:
    """The path to send upstream. A client whose base URL already ends
    with the request path's first segment (base .../api, path api/alpha/
    decisions, as OpenRouter's Decisions SDK sends it) must not get that
    segment twice."""
    # The path arrives decoded once, and that text is what was judged. It
    # goes out encoded again, so the upstream decodes it back to the same
    # text: a ? or # stays part of the address, and a doubly encoded
    # character is not decoded a second time into a different address.
    path = quote(path, safe="/:@!$&'()*+,;=~-._")
    base_path = str(client.base_url.path or "").rstrip("/")
    first, _, rest = path.partition("/")
    if base_path and rest and base_path.endswith("/" + first):
        return "/" + rest
    return "/" + path


def _upstream_client(app, path: str) -> httpx.AsyncClient:
    """Zero-config routing: Anthropic-format knocks go to the Anthropic
    client when it exists (auto mode); everything else uses the default
    client. Explicit configuration never creates the second client, so an
    explicit upstream always wins."""
    if _is_bedrock(path):
        gateway = getattr(app.state, "client_bedrock_gateway", None)
        if gateway is not None:
            return gateway
        bedrock = getattr(app.state, "client_bedrock", None)
        if bedrock is not None:
            return bedrock
    anthropic = getattr(app.state, "client_anthropic", None)
    if anthropic is not None and _wire_format(path) == "anthropic":
        return anthropic
    return app.state.client


def _retry_bedrock_signer(app) -> None:
    """A Bedrock call arrived and the ledger has no signer: try the chain
    again (throttled to once per 5s). Credentials often appear AFTER the
    ledger started — `aws login`, a fixed profile, an installed dependency —
    and demanding a restart for each turned one expired session into an
    hour of digging on user zero's machine."""
    now = time.time()
    if now - getattr(app.state, "bedrock_retry_at", 0.0) < 5.0:
        return
    app.state.bedrock_retry_at = now
    signer = BedrockSigner.from_environment()
    if signer is None:
        return
    app.state.bedrock_signer = signer
    app.state.client_bedrock = httpx.AsyncClient(
        base_url=signer.endpoint, timeout=upstream_timeouts(getattr(app.state, "upstream_timeout", DEFAULT_UPSTREAM_TIMEOUT)))
    if getattr(app.state, "leader", None):
        app.state.client_bedrock.event_hooks["request"].append(app.state.leader.before_dispatch)


def _is_bedrock(path: str) -> bool:
    # Both Bedrock wires (invoke and converse) ride the signed upstream.
    return providers.for_path(path).name == "bedrock"


def _outbound_headers(app, client: httpx.AsyncClient, path: str, method: str,
                      headers: dict, body: bytes, query: dict) -> dict:
    """The headers that actually go upstream. For Bedrock this is where the
    ledger signs: after the final body and headers, over the exact URL the
    client is about to send, with the inbound signature stripped. A call
    bound for a configured Bedrock gateway is never signed, even when the
    ledger also holds AWS credentials."""
    signer = getattr(app.state, "bedrock_signer", None)
    if (signer is None or not _is_bedrock(path)
            or client is getattr(app.state, "client_bedrock_gateway", None)):
        return headers   # gateway mode: the call travels as the agent sent it
    url = str(client.base_url).rstrip("/") + _upstream_path(client, path)
    if query:
        url += "?" + httpx.QueryParams(query).__str__()
    return signer.sign(method, url, headers, body)


def wire_format_mismatch(path: str, upstream_url: str) -> str:
    """The single most confusing misconfiguration: an Anthropic-shaped call
    sent to an OpenAI upstream (or vice versa). The provider answers 404 with
    no body and the agent reports 'that model does not exist', which sends
    people hunting for the wrong problem. Returns a hint, or "" when the pair
    is fine or unknown."""
    sent = _wire_format(path)
    host = (urlparse(upstream_url or "").hostname or "").lower()
    def _is(domain: str) -> bool:
        return host == domain or host.endswith("." + domain)
    serves = ("anthropic" if _is("anthropic.com")
              else "openai" if _is("openai.com") else "")
    if not sent or not serves or sent == serves:
        return ""   # gateways and local servers are none of our business
    return (f"This is a {sent}-format request but the proxy's upstream is "
            f"{upstream_url}, which serves {serves}. Point "
            f"AGENTICLEDGER_UPSTREAM_URL (or [proxy] upstream_url) at the "
            f"right provider — one proxy fronts one provider at a time.")


_warned_mismatch = False


def _warn_wire_mismatch(hint: str) -> None:
    """Say it in the terminal too, once — the person debugging is usually
    watching the log, not the dashboard."""
    global _warned_mismatch
    if not _warned_mismatch:
        _warned_mismatch = True
        logger.warning("Upstream mismatch: %s", hint)


def _is_probe_request(body_json) -> bool:
    """Claude Code's quota probe: one tiny user message, no tools, no system.
    It fails routinely and means nothing about the agent's health."""
    if not isinstance(body_json, dict):
        return False
    msgs = body_json.get("messages")
    if not isinstance(msgs, list) or len(msgs) != 1:
        return False
    m = msgs[0]
    content = m.get("content") if isinstance(m, dict) else None
    return (isinstance(m, dict) and m.get("role") == "user"
            and isinstance(content, str) and len(content) <= 24
            and not body_json.get("tools") and not body_json.get("system"))


def _classify_failure(status: int, body_json, detail: str) -> str:
    """Red should mean 'your agent had a problem'. A failing probe is
    routine; an upstream 429/503/529 is the provider having a moment, which
    clients retry through. Both get prefixes (like 'blocked:') so every
    aggregate can keep them out of the error count while the call itself
    still shows what happened."""
    if _is_probe_request(body_json):
        return f"probe: {detail}"
    if status in (429, 503, 529):
        return f"transient: {detail}"
    return detail


def _extract_error(resp: httpx.Response, where: str = "") -> str:
    """Why did this call fail? Always answerable: the provider's own message
    when it sent one, and otherwise the status and the endpoint that
    produced it. A red badge with no reason is a dead end for the reader."""
    message = ""
    try:
        body = resp.json()
        err = body.get("error", {})
        message = err.get("message") or "" if isinstance(err, dict) else str(err)
    except Exception:
        message = ""
    if not message:
        message = (resp.text or "").strip()[:300]
    head = f"upstream {resp.status_code}" + (f" on {where}" if where else "")
    return f"{head}: {message}" if message else f"{head} (no error body)"


def _extract_meta(request: Request, body_json: Optional[dict] = None) -> dict:
    import datetime
    h = request.headers
    # Explicit headers always win; fingerprint detection only fills the gaps
    # (framework tag, agent identity, and a real per-run session id for
    # clients like Claude Code that never send x-agenticledger-* headers).
    detected = detect_agent(h, body_json)
    # The headerless fallback is a per-agent daily bucket. It must never be
    # shared across agents: a date-only bucket once filed Claude Code's
    # anonymous utility calls into OpenClaw's run because both fell back to
    # the same session and the run rides the session.
    _who = detected["framework"] or detected["agent_name"] or "unattributed"
    session_id = (
        h.get("x-agenticledger-session-id")
        or detected["session_id"]
        or f"auto-{_who}-{datetime.date.today().isoformat()}"
    )
    return {
        "session_id":       session_id,
        "user_id":          h.get("x-agenticledger-user-id") or detected.get("user_id"),
        "agent_name":       h.get("x-agenticledger-agent-name") or detected["agent_name"],
        "app_id":           h.get("x-agenticledger-app-id") or detected.get("app_id"),
        "parent_action_id": h.get("x-agenticledger-parent-action-id"),
        "environment":      h.get("x-agenticledger-environment", "development"),
        "handoff_from":     h.get("x-agenticledger-handoff-from"),
        "handoff_to":       h.get("x-agenticledger-handoff-to"),
        "framework":        h.get("x-agenticledger-framework") or detected["framework"],
        "run_id":           h.get("x-agenticledger-run-id"),
        "iteration":        _int_or_none(h.get("x-agenticledger-iteration")),
    }


def _int_or_none(value) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _response_headers(
    upstream_headers: httpx.Headers,
    action_id: str | None,
    meta: dict,
) -> dict:
    # httpx decodes the body. Starlette recomputes its length for buffered
    # responses and leaves it unset for streams.
    strip = {"content-encoding", "transfer-encoding", APPROVAL_HEADER, "x-agenticledger-model",
             "x-agenticledger-attempts", "x-agenticledger-cache"}
    if "content-encoding" in upstream_headers:
        strip.add("content-length")
    headers = {
        k: v for k, v in upstream_headers.items()
        if k.lower() not in strip
    }
    if action_id:
        headers["x-agenticledger-action-id"] = action_id
    if meta.get("session_id"):
        headers["x-agenticledger-session-id"] = meta["session_id"]
    return headers


def _spawn_capture(app: FastAPI, capture, job: _CaptureJob, action_id: Optional[str]) -> asyncio.Task:
    """Schedule a capture without awaiting it. The task set holds strong
    references until each task completes, so the event loop can't GC them."""
    async def _run() -> None:
        try:
            await capture(job)
        except Exception:
            _record_capture_drop(app, action_id)
            release_reservation(job.reservation)

    task = asyncio.get_running_loop().create_task(_run())
    app.state.capture_tasks.add(task)
    task.add_done_callback(app.state.capture_tasks.discard)
    return task

