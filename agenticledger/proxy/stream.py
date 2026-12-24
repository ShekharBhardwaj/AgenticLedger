"""
SSE chunk accumulation for streaming LLM responses.

Reconstructs a CanonicalResponse from accumulated SSE chunks in any of the
three wire formats the proxy captures:

- OpenAI chat completions (``choices[].delta`` chunks) — also what LiteLLM
  emits regardless of the underlying model.
- Anthropic native (``message_start`` / ``content_block_delta`` events, each
  carrying a ``type`` field).
- OpenAI Responses API (``response.*`` typed events, emitted by the OpenAI
  Agents SDK among others).
"""

import json
import re
from typing import Optional

from .normalize import CanonicalResponse

# Added to the record of a failed streamed call when the server's answer
# names the usage option and the ledger was the one that added it. The client
# did not send that option, so the server's own message would otherwise point
# at nothing the reader can find. Fixed text, no request content.
USAGE_OPTION_REFUSED_HINT = (
    "This server's answer names the usage option the ledger added to the streamed call "
    "(stream_options.include_usage). If the server does not accept that option, set stream "
    "usage to off (Settings, or AGENTICLEDGER_STREAM_USAGE=off) and restart. Off applies to "
    "every server this ledger talks to")


def is_stream_error(detail: Optional[str]) -> bool:
    """HTTP 200 can precede a terminal error. Budget warnings come first
    in combined capture details. Keep in sync with the store's error count."""
    return bool(detail and (detail.startswith("stream_error:") or
                            (detail.startswith("budget_warning:") and "; stream_error:" in detail)))


def call_failed(status_code: Optional[int], detail: Optional[str]) -> bool:
    """A provider failure, excluding local refusals, probes and transient responses."""
    return is_stream_error(detail) or (
        status_code not in (None, 200)
        and not (detail or "").startswith(("blocked:", "transient:", "probe:"))
    )


def reconstruct_from_sse(body: bytes, latency_ms: float, model_id: str = "",
                         path: Optional[str] = None) -> CanonicalResponse:
    """Reconstruct a CanonicalResponse from a raw response stream. With a
    path, an adapter that owns a binary stream format (Bedrock) decodes its
    own bytes; otherwise the format is sniffed from the first SSE data line
    by the provider registry (Responses-API events carry "response.*"
    types, so they are checked before the generic Anthropic type check;
    OpenAI chunks are the fallback)."""
    from . import providers
    if path is not None:
        adapter = providers.for_path(path)
        if adapter.binary_stream:
            return adapter.reconstruct_stream(body, latency_ms, model_id)
    text = body.decode("utf-8", errors="replace")
    return providers.for_stream(_first_json_chunk(text)).reconstruct_stream(body, latency_ms, model_id)


def detect_stream_error(body: bytes, path: Optional[str] = None) -> Optional[str]:
    """Return the message of a mid-stream error event, if the stream carries one.

    Providers can fail after a 200 status is sent (e.g. Anthropic
    ``overloaded_error`` after ``message_start``); without this check such
    calls would be recorded as clean 200s with silently truncated content.
    """
    from . import providers
    if path is not None:
        adapter = providers.for_path(path)
        if adapter.binary_stream:
            return adapter.stream_error(body)
    text = body.decode("utf-8", errors="replace")
    return providers.for_stream(_first_json_chunk(text)).stream_error(body)


# The event that closes a stream, per wire format: `[DONE]` for OpenAI chat
# completions, `message_stop` for Anthropic messages, `response.completed` or
# `response.incomplete` for OpenAI Responses.
_CLOSING_EVENTS = (b"message_stop", b"response.completed", b"response.incomplete")
_DONE_LINES = (b"data: [DONE]", b"data:[DONE]")


def stream_finished(body: bytes) -> bool:
    """True when the stream already carried its own closing event.

    A client may hang up as soon as it reads that event (the OpenAI SDK
    does), before the upstream has closed its side. Every byte of the answer
    was delivered, so the call is whole and not a partial one.

    The closing event must be a whole line of the stream, so answer text
    that merely mentions one does not count, and a named closing event must
    have arrived complete. Formats with no closing event (Gemini, Bedrock)
    are never reported as finished here.
    """
    lines = [line.strip() for line in re.split(rb"\r\n|\n|\r", bytes(body[-1_048_576:]))]
    last = len(lines) - 1
    while last >= 0 and (not lines[last] or lines[last].startswith(b":")):
        last -= 1          # blank lines and keep-alive comments after the end
    if last < 0:
        return False
    if lines[last] in _DONE_LINES:
        return True
    if b"" not in lines[last + 1:-1]:
        return False       # the last event is still arriving
    first = last
    while first > 0 and lines[first - 1]:
        first -= 1
    event = lines[first:last + 1]
    if any(line in (b"event: " + name, b"event:" + name) for line in event for name in _CLOSING_EVENTS):
        return True
    data = b"".join(line[5:].strip() for line in event if line.startswith(b"data:"))
    try:
        parsed = json.loads(data)
    except ValueError:
        return False
    return isinstance(parsed, dict) and str(parsed.get("type", "")).encode() in _CLOSING_EVENTS


from .providers.base import first_json_chunk as _first_json_chunk  # noqa: E402
