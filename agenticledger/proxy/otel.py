"""
OpenTelemetry export for Agentic Ledger.

Each intercepted LLM call becomes an OTel span sent to any OTLP-compatible
collector: Grafana Tempo, Jaeger, Honeycomb, Datadog, Dynatrace, etc.

Install the optional dependency group:
    pip install "agentic-ledger[otel]"

Configure via environment variables (see __main__.py):
    AGENTICLEDGER_OTEL_ENDPOINT      OTLP/HTTP base URL, e.g. http://localhost:4318
    AGENTICLEDGER_OTEL_SERVICE_NAME  Reported service.name (default: agenticledger)
    AGENTICLEDGER_OTEL_HEADERS       Comma-separated key=value pairs for auth headers

Trace structure:
    All calls that share a session_id are grouped into a single trace.
    Parent-child relationships follow x-agenticledger-parent-action-id.
    Follows GenAI semantic conventions (gen_ai.*) where applicable.
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# Lazy-initialized tracer — None until init_otel() is called successfully.
_tracer = None

# Maps session_id → OTel trace_id (128-bit int) so all calls in a session
# share one trace.
_session_traces: dict[str, int] = {}

# Maps action_id → SpanContext so child calls can reference their parent span.
_span_contexts: dict[str, object] = {}


def init_otel(
    endpoint: str,
    service_name: str = "agenticledger",
    headers: Optional[dict[str, str]] = None,
) -> None:
    """Initialize the OTLP exporter.  Safe to call multiple times (idempotent)."""
    global _tracer
    if _tracer is not None:
        return

    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import SERVICE_NAME, Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        logger.error(
            "OpenTelemetry packages missing. "
            "Install with: pip install 'agentic-ledger[otel]'"
        )
        return

    # Surface OTLP export errors in logs
    import logging as _logging
    _logging.getLogger("opentelemetry.exporter.otlp").setLevel(_logging.WARNING)
    _logging.getLogger("opentelemetry.sdk.trace.export").setLevel(_logging.WARNING)

    resource = Resource({SERVICE_NAME: service_name})
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(
        endpoint=f"{endpoint.rstrip('/')}/v1/traces",
        headers=headers or {},
    )
    # BatchSpanProcessor exports in a background thread — does not block the async event loop
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer("agenticledger", schema_url="https://opentelemetry.io/schemas/1.24.0")
    logger.info("Agentic Ledger OTel export enabled → %s", endpoint)
    _init_audit_logs(endpoint, resource, headers or {})


# Audit rows leave the box as OTLP log records on the same endpoint, so a
# collector can land them in Datadog, Splunk or Sentinel. None until
# init_otel() succeeds; emit_audit_log() is a no-op before that.
_audit_logger = None


def _init_audit_logs(endpoint: str, resource, headers: dict) -> None:
    global _audit_logger
    if _audit_logger is not None:
        return
    try:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    except ImportError:
        logger.warning("OTel SDK has no log export in this install; audit rows stay local")
        return
    provider = LoggerProvider(resource=resource)
    provider.add_log_record_processor(BatchLogRecordProcessor(
        OTLPLogExporter(endpoint=f"{endpoint.rstrip('/')}/v1/logs", headers=headers)))
    _audit_logger = provider.get_logger("agenticledger.audit")
    logger.info("Agentic Ledger audit rows also exported as OTLP logs")


def emit_audit_log(entry: dict) -> None:
    """One audit row as an OTLP log record with the row's fields as
    attributes; the row_hash rides along so the copy is an external anchor."""
    if _audit_logger is None:
        return
    try:
        from opentelemetry._logs import SeverityNumber
        from opentelemetry.sdk._logs import LogRecord
        attrs = {f"agenticledger.audit.{k}": v for k, v in entry.items() if v is not None}
        record = LogRecord(
            timestamp=int(float(entry.get("timestamp") or 0) * 1e9),
            severity_number=SeverityNumber.INFO,
            severity_text="INFO",
            body=f"{entry.get('action')} {entry.get('target') or ''}".strip(),
            attributes=attrs,
        )
        _audit_logger.emit(record)
    except Exception:
        logger.debug("audit log export skipped", exc_info=True)


def emit_span(
    action_id: str,
    req,   # CanonicalRequest
    resp,  # CanonicalResponse
    *,
    session_id: Optional[str] = None,
    parent_action_id: Optional[str] = None,
    agent_name: Optional[str] = None,
    user_id: Optional[str] = None,
    environment: str = "development",
    handoff_from: Optional[str] = None,
    handoff_to: Optional[str] = None,
    status_code: int = 200,
    stream_error: bool = False,
    **_: object,  # absorb extra meta fields (app_id, etc.) without error
) -> None:
    """Emit one OTel span for an intercepted LLM call.  Never raises."""
    if _tracer is None:
        return

    try:

        from opentelemetry import context as otel_context
        from opentelemetry import trace
        from opentelemetry.trace import NonRecordingSpan, SpanContext, StatusCode, TraceFlags

        # ── Determine trace_id (one trace per session) ────────────────────────
        if session_id:
            if session_id not in _session_traces:
                _session_traces[session_id] = _uuid_to_trace_id(session_id)
            trace_id = _session_traces[session_id]
        else:
            trace_id = _uuid_to_trace_id(action_id)

        # ── Establish parent context ──────────────────────────────────────────
        parent_ctx: object | None = None
        if parent_action_id and parent_action_id in _span_contexts:
            parent_ctx = otel_context.Context()
            parent_ctx = trace.set_span_in_context(
                NonRecordingSpan(_span_contexts[parent_action_id]), parent_ctx
            )
        else:
            # No real parent, but we still need to anchor to our trace_id.
            # Use a synthetic remote span as the trace root — it won't be exported.
            root_sc = SpanContext(
                trace_id=trace_id,
                span_id=_uuid_to_span_id(action_id + "_root"),
                is_remote=True,
                trace_flags=TraceFlags(TraceFlags.SAMPLED),
            )
            parent_ctx = trace.set_span_in_context(NonRecordingSpan(root_sc))

        # ── Build span attributes (GenAI semantic conventions) ────────────────
        attrs: dict[str, object] = {
            "gen_ai.system":          req.provider,
            "gen_ai.operation.name":  "chat",
            "gen_ai.request.model":   req.model_id,
            "agenticledger.action_id":  action_id,
            "agenticledger.environment": environment,
            "agenticledger.latency_ms":  resp.latency_ms,
            "http.status_code":        status_code,
        }
        if resp.tokens_in is not None:
            attrs["gen_ai.usage.input_tokens"] = resp.tokens_in
        if resp.tokens_out is not None:
            attrs["gen_ai.usage.output_tokens"] = resp.tokens_out
        if resp.stop_reason:
            attrs["gen_ai.response.finish_reasons"] = [resp.stop_reason]
        if resp.cost_usd is not None:
            attrs["agenticledger.cost_usd"] = resp.cost_usd
        if session_id:
            attrs["agenticledger.session_id"] = session_id
        if agent_name:
            attrs["agenticledger.agent_name"] = agent_name
        if user_id:
            attrs["agenticledger.user_id"] = user_id
        if handoff_from:
            attrs["agenticledger.handoff_from"] = handoff_from
        if handoff_to:
            attrs["agenticledger.handoff_to"] = handoff_to
        if req.temperature is not None:
            attrs["gen_ai.request.temperature"] = req.temperature
        if req.max_tokens is not None:
            attrs["gen_ai.request.max_tokens"] = req.max_tokens

        # ── Create and close span (synchronous SDK — no async needed) ─────────
        span_name = f"llm.chat {req.provider}/{req.model_id}"
        start_ns = int(req.timestamp * 1e9)
        end_ns = start_ns + int(resp.latency_ms * 1e6)

        span = _tracer.start_span(
            span_name,
            context=parent_ctx,
            start_time=start_ns,
            attributes=attrs,
        )

        # Store this span's context so children can reference it.
        _span_contexts[action_id] = span.get_span_context()

        if stream_error:
            span.set_status(StatusCode.ERROR, "Provider stream failed")
        elif status_code != 200:
            span.set_status(StatusCode.ERROR, f"HTTP {status_code}")

        span.end(end_time=end_ns)

    except Exception as exc:
        logger.warning("OTel emit failed: %s", exc)


def emit_tool_span(row: dict, method: str, request_id=None) -> None:
    """One span for a call through the tool gateway. Never raises.

    Names follow the OpenTelemetry conventions for MCP, which are still
    marked Development. Arguments and results are opt-in there and are
    not exported here: content stays in the ledger.
    """
    if _tracer is None:
        return
    try:
        from opentelemetry import trace
        from opentelemetry.trace import (
            NonRecordingSpan,
            SpanContext,
            SpanKind,
            StatusCode,
            TraceFlags,
        )

        session_id = row.get("session_id")
        if session_id:
            trace_id = _session_traces.setdefault(session_id, _uuid_to_trace_id(session_id))
        else:
            trace_id = _uuid_to_trace_id(row["id"])
        root = SpanContext(trace_id=trace_id, span_id=_uuid_to_span_id(row["id"] + "_root"),
                           is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED))
        attrs: dict[str, object] = {
            "mcp.method.name": method,
            "network.transport": "tcp",
            "network.protocol.name": "http",
            "agenticledger.tool_call_id": row["id"],
            "agenticledger.agent_name": row["agent"],
            "agenticledger.tool_server": row["server"],
            "agenticledger.outcome": row["outcome"],
            # Who vouched for the caller, and the grants or rules that decided. Names only.
            "agenticledger.issuer": row.get("issuer") or "",
            "agenticledger.decided_by": [str(name) for name in row.get("decided_by") or []],
            # The ledger's own reference for a kept session. Never the session ID a client holds.
            "agenticledger.tool_session": row.get("tool_session") or "",
        }
        if row["kind"] == "tool":
            attrs["gen_ai.operation.name"] = "execute_tool"
        if row.get("tool"):
            attrs["gen_ai.prompt.name" if row["kind"] == "prompt" else "gen_ai.tool.name"] = row["tool"]
        if request_id is not None:
            attrs["jsonrpc.request.id"] = str(request_id)
        for key in ("session_id", "run_id", "user_id", "reason"):
            if row.get(key):
                attrs["agenticledger." + key] = row[key]
        if row.get("latency_ms") is not None:
            attrs["agenticledger.latency_ms"] = row["latency_ms"]
        # A tool that answered with an error is "_OTHER" in the convention.
        failure = {"tool_error": "_OTHER", "failed": "delivery_failed", "denied": "access_denied",
                   "stopped": "stopped"}.get(row["outcome"])
        if failure:
            attrs["error.type"] = failure
        # Only a tool or prompt name goes in the span name. Resource addresses stay out.
        name = f"{method} {row['tool']}" if row.get("tool") else method
        start_ns = int(row["timestamp"] * 1e9)
        span = _tracer.start_span(name, context=trace.set_span_in_context(NonRecordingSpan(root)),
                                  kind=SpanKind.SERVER, start_time=start_ns, attributes=attrs)
        if failure:
            span.set_status(StatusCode.ERROR, row.get("reason") or row["outcome"])
        span.end(end_time=start_ns + int((row.get("latency_ms") or 0) * 1e6))
    except Exception as exc:
        logger.warning("OTel emit failed: %s", exc)


def _uuid_to_trace_id(uid: str) -> int:
    """Convert any string to a 128-bit int for use as an OTel trace ID."""
    import hashlib
    digest = hashlib.sha256(uid.encode()).hexdigest()
    return int(digest[:32], 16) or 1  # OTel requires non-zero


def _uuid_to_span_id(uid: str) -> int:
    """Convert a UUID-like string to a 64-bit int for use as an OTel span ID."""
    import hashlib
    digest = hashlib.sha256(uid.encode()).hexdigest()
    return int(digest[:16], 16) or 1  # OTel requires non-zero
