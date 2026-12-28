"""
Normalize provider-native request/response formats to Agentic Ledger's
canonical internal schema.

Canonical request:  { messages, tools, model_id, provider, timestamp,
                      system_prompt, temperature, max_tokens, tool_results }
Canonical response: { content, tool_calls, stop_reason, tokens_in,
                      tokens_out, latency_ms, cost_usd,
                      cache_read_tokens, cache_write_tokens, thinking,
                      reasoning_tokens, cache_write_1h_tokens }

Token semantics follow the provider's wire format: Anthropic's tokens_in
EXCLUDES cache reads/writes (they are reported separately), OpenAI's
tokens_in INCLUDES cached tokens (cache_read_tokens is the cached subset).
Reasoning tokens are a subset of output. One-hour cache writes are a subset
of cache_write_tokens. Neither is added to its parent counter.

Never store provider-native formats as source of truth.
"""

from dataclasses import dataclass
from typing import Optional


@dataclass
class CanonicalRequest:
    messages: list[dict]
    model_id: str
    provider: str
    timestamp: float
    tools: Optional[list[dict]] = None
    system_prompt: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    tool_results: Optional[list[dict]] = None  # results fed into this call


@dataclass
class CanonicalResponse:
    content: Optional[str]
    tool_calls: Optional[list[dict]]
    stop_reason: Optional[str]
    tokens_in: Optional[int]
    tokens_out: Optional[int]
    latency_ms: float
    cost_usd: Optional[float] = None
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    thinking: Optional[str] = None
    reasoning_tokens: Optional[int] = None
    cache_write_1h_tokens: Optional[int] = None
    # Transient billing metadata for the stored pricing evidence.
    pricing_model_id: Optional[str] = None
    provider_cost_usd: Optional[float] = None


# Roles that carry the standing instructions. OpenAI's newer models call
# the system message "developer"; both mean the same thing to a reader.
SYSTEM_ROLES = ("system", "developer")


def content_text(content) -> str:
    """The plain text of a message's content, which arrives either as one
    string or as a list of parts ({"type": "text", "text": ...}, the
    Responses API's "input_text", or bare strings)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, dict) and isinstance(part.get("content"), (str, list)):
                # A whole message item where a part was expected, as in
                # Responses "instructions" given as a list of items.
                parts.append(content_text(part["content"]))
        return "\n".join(p for p in parts if p)
    return ""


def system_text(messages) -> Optional[str]:
    """The system prompt carried inside a message list: the text of the
    first system or developer message that has any, or None."""
    if not isinstance(messages, list):
        return None
    for msg in messages:
        if isinstance(msg, dict) and isinstance(msg.get("role"), str) \
                and msg["role"] in SYSTEM_ROLES:
            text = content_text(msg.get("content"))
            if text:
                return text
    return None


def with_system_prompt(row: dict) -> dict:
    """Fill a stored call's empty system prompt from its own messages.
    Calls recorded before the recorder read every shape kept the prompt
    in their messages and left the column empty; this reads it back, so
    old records show it without being rewritten."""
    if not row.get("system_prompt") and "messages" in row:
        found = system_text(row.get("messages"))
        if found:
            row["system_prompt"] = found
    return row


def detect_provider(path: str, model: str) -> str:  # noqa: ARG001
    """The provider label for a request path. Path is authoritative: it
    reflects the wire format in use (a Claude model routed through LiteLLM
    on /v1/chat/completions speaks OpenAI). Dispatch lives in the provider
    registry; this keeps the historical entry point."""
    from . import providers  # lazy: the adapters import this module's dataclasses
    return providers.for_path(path).name


def normalize_request(body: dict, path: str) -> CanonicalRequest:
    from . import providers
    return providers.for_path(path).normalize_request(body, path)


def normalize_response(body: dict, latency_ms: float, model_id: str = "") -> CanonicalResponse:
    from . import providers
    return providers.for_response(body).normalize_response(body, latency_ms, model_id)


def _extract_tool_results(messages: list[dict]) -> Optional[list[dict]]:
    from .providers.base import extract_tool_results
    return extract_tool_results(messages)
