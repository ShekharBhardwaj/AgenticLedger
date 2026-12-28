"""The readable record of each call through the tool gateway.

The audit trail says who called which tool and whether it was delivered.
This record adds what went in and what came back, under the same capture
and redaction settings as model calls. It never decides whether a call is
allowed. It only describes what happened.
"""
import json
import logging
import time
import uuid

from fastapi import HTTPException

from .otel import emit_tool_span
from .redact import CAPTURE_METADATA

logger = logging.getLogger(__name__)

# The most of one value that is kept, as UTF-8 bytes of its JSON text.
LIMIT = 64 * 1024
_LABELS = {"session_id": "x-agenticledger-session-id", "run_id": "x-agenticledger-run-id",
           "user_id": "x-agenticledger-user-id"}
_METHODS = {"tool": "tools/call", "resource": "resources/read", "prompt": "prompts/get"}
# The issuer recorded for a credential the ledger made itself. A caller an
# identity service vouches for is recorded under that issuer's configured name.
ISSUER = "agenticledger"


# What each reason code means, in the words every screen and report uses.
REASONS = {
    "not_granted": "Refused. This agent has no grant for it.",
    "forbidden": "Refused. A rule forbids it.",
    "policy_error": "Refused. A rule could not be evaluated, so nothing was allowed.",
    "unsafe_arguments": "Refused. An argument name starts with two underscores, which the rules must never see.",
    "no_server_access": "Refused. This agent has no access to that tool server.",
    "operator_stop": "Refused. Stop all calls was on.",
    "run_stopped": "Refused. This run was stopped by the operator.",
    "interrupted": "Stopped while in flight. It may or may not have reached the tool server.",
    "session_ended": "Nothing was sent. The session with the tool server had ended. The agent starts a new one.",
    "session_lost": "The tool server had dropped the session, so the call did not run. The agent starts a new one.",
    "destination_not_local": "Nothing was sent. The tool server's name pointed outside the allowed network ranges.",
    "no_confirmed_result": "No confirmed result. The call may or may not have reached the tool server.",
}


async def visible_search(store, query, limit, scope=None):
    """Newest matching records the person may see. Project visibility is
    applied before the limit, one page at a time, so a full page of hidden
    rows never hides a visible match behind it."""
    if scope is None or scope.unscoped:
        return await store.search_gateway_calls(query, limit)
    found, before, verdicts, size = [], None, {}, max(limit, 50)
    while len(found) < limit:
        page = await store.search_gateway_calls(query, size, before=before)
        for row in page:
            key = (row.get("session_id"), row.get("run_id"))
            if key not in verdicts:
                verdicts[key] = await visible(store, scope, row)
            if verdicts[key] and len(found) < limit:
                found.append(row)
        if len(page) < size:
            break
        before = (page[-1]["timestamp_unix"], page[-1]["id"])
    return found


async def visible(store, scope, row):
    """A record is filed with its session, or with its run when it names no session."""
    if scope is None or scope.unscoped:
        return True
    if row.get("session_id"):
        calls = await store.get_session(row["session_id"])
        return scope.allows_calls(calls) if calls else scope.allows_row(row)
    return bool(row.get("run_id")) and scope.allows_row(row)


def labels(headers):
    """The caller's own labels for a call. They file it under a mission and
    are never used to decide whether it is allowed."""
    found = {}
    for key, header in _LABELS.items():
        value = headers.get(header, "").strip()
        if len(value) > 256 or not value.isprintable():
            raise ValueError(header)
        found[key] = value or None
    return found


def _without_binary(value):
    """Images, audio and file bodies are replaced by their size. Their type stays beside them."""
    if isinstance(value, list):
        return [_without_binary(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        binary = isinstance(item, str) and (key == "blob" or (key == "data" and value.get("type") in ("image", "audio")))
        out[key] = f"[binary, {len(item) * 3 // 4} bytes, not stored]" if binary else _without_binary(item)
    return out


def stored(value, level, redactor):
    """What is kept of arguments or a result, and whether it was cut short."""
    if value is None or level == CAPTURE_METADATA:
        return None, False
    value = _without_binary(value)
    if redactor is not None and redactor.enabled:
        value = redactor.scrub(value)
    text = json.dumps(value, ensure_ascii=False).encode()
    if len(text) <= LIMIT:
        return value, False
    return {"cut_short": text[:LIMIT].decode("utf-8", "ignore"), "full_size_bytes": len(text)}, True


def carried(actor):
    """The roles and attributes the caller's verified credential carried, as the rules saw them."""
    roles, attributes = getattr(actor, "roles", ()), getattr(actor, "attributes", {})
    return {"roles": list(roles), "attributes": dict(attributes)} if roles or attributes else None


class Recorder:
    def __init__(self, app, level, redactor):
        self.app, self.level, self.redactor = app, level, redactor
        app.state.gateway_record_failures = 0

    def start(self, actor, server, kind, item, tool, arguments, marks, request_id=None):
        return Record(self, actor, server, kind, item, tool, arguments, marks, request_id)


class Record:
    """One row, from the moment a call is named to the moment its outcome is known."""

    def __init__(self, recorder, actor, server, kind, item, tool, arguments, marks, request_id):
        self.recorder, self.request_id, self.started = recorder, request_id, time.monotonic()
        self.run_id = marks.get("run_id")
        # A resource address is content, kept only when content is captured.
        sent = {"uri": item} if kind == "resource" else arguments
        kept, cut = stored(sent, recorder.level, recorder.redactor)
        self.row = {
            "id": str(uuid.uuid4()), "timestamp": time.time(), "latency_ms": None,
            # A caller from an identity service is written as the rules see it: "issuer:subject".
            "agent": getattr(actor, "entity", "") or actor.name, "token_id": actor.token_id, "issuer": getattr(actor, "issuer", ISSUER),
            "attributes": carried(actor),
            "server": server, "tool": tool, "kind": kind, **marks,
            "arguments": kept, "result": None, "outcome": "sent", "reason": None,
            "decided_by": ["grants"], "truncated": cut, "tool_session": None,
        }

    def within(self, ref):
        """The kept session this call used. Calls that share one shared the tool server's state."""
        self.row["tool_session"] = ref

    def decided(self, decision):
        """Which rules decided this call. Set before the row is first written."""
        self.row["decided_by"] = list(decision.rules + tuple("!" + name for name in decision.errors))

    def _elapsed(self):
        return round((time.monotonic() - self.started) * 1000, 1)

    def _failed(self, what):
        self.recorder.app.state.gateway_record_failures += 1
        logger.warning("Tool gateway record %s for call %s", what, self.row["id"], exc_info=True)

    def _emit(self):
        emit_tool_span(self.row, _METHODS[self.row["kind"]], self.request_id)

    async def open(self):
        """Written before the call goes out. A call that cannot be recorded is not sent."""
        try:
            await self.recorder.app.state.store.save_gateway_call(self.row)
        except Exception:
            self._failed("could not be opened")
            raise HTTPException(503, "Nothing was sent. The call could not be recorded.") from None

    async def refuse(self, outcome, reason):
        """A call that never went out. The refusal stands even if this row cannot be written."""
        self.row.update(outcome=outcome, reason=reason, latency_ms=self._elapsed())
        try:
            await self.recorder.app.state.store.save_gateway_call(self.row)
        except Exception:
            self._failed("of a refusal could not be written")
        self._emit()

    async def close(self, outcome, reason=None, result=None):
        """The caller's answer never depends on this write."""
        kept, cut = stored(result, self.recorder.level, self.recorder.redactor)
        self.row.update(outcome=outcome, reason=reason, result=kept, latency_ms=self._elapsed(),
                        truncated=self.row["truncated"] or cut)
        try:
            await self.recorder.app.state.store.finish_gateway_call(
                self.row["id"], outcome=outcome, reason=reason, result=kept,
                latency_ms=self.row["latency_ms"], truncated=cut)
        except Exception:
            self._failed("could not be closed")
        self._emit()
