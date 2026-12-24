"""The provider registry: one ordered walk answers every dispatch
question. Order matters and mirrors the pre-adapter dispatch exactly:
the Responses API claims first (its paths and events are the most
specific), Anthropic second, and the OpenAI chat wire is the fallback
for everything else, which is also what gateways speak.

To add a provider: one module implementing base.Provider, one entry
here, an attribution story, and fixtures in tests/fixtures/wire that
the parity harness replays.
"""

from typing import Optional

from .anthropic import AnthropicProvider
from .azure import AzureProvider
from .base import Provider
from .bedrock import BedrockProvider
from .bedrock_converse import BedrockConverseProvider
from .decisions import DecisionsProvider
from .openai import OpenAIProvider
from .responses import ResponsesProvider

PROVIDERS: tuple[Provider, ...] = (
    ResponsesProvider(),
    DecisionsProvider(),  # OpenRouter's /api/alpha/decisions (Jev and other decision models)
    BedrockProvider(),  # model/<id>/invoke paths; Anthropic-shaped bodies, binary streams
    BedrockConverseProvider(),  # model/<id>/converse paths; Converse bodies, direct-JSON frames
    AnthropicProvider(),
    AzureProvider(),    # OpenAI's wire under a deployment path; claims by path only
    OpenAIProvider(),   # fallback: must stay last
)


# /engines/<model>/chat/completions carries a model name in the address. The
# adapters below look for words in the path, so the name is taken out first:
# a model called "my-messages-model" must not change which format is read.
def _mask_engine(path: str) -> str:
    core = path.rstrip("/")
    if not core.endswith("/completions"):
        return path
    body = core[:-len("/completions")]
    at = body.find("engines/")
    while at != -1:
        if (at == 0 or body[at - 1] == "/") and len(body) > at + 8:
            return f"{body[:at]}engines/-/completions{path[len(core):]}"
        at = body.find("engines/", at + 1)
    return path


def for_path(path: str) -> Provider:
    path = _mask_engine(path)
    return next(p for p in PROVIDERS if p.matches_path(path))


def for_response(body: dict) -> Provider:
    return next(p for p in PROVIDERS if p.matches_response(body))


def for_stream(first_chunk: Optional[dict]) -> Provider:
    return next(p for p in PROVIDERS if p.matches_stream(first_chunk))


def streams(path: str, body: dict) -> bool:
    """Whether this request is a streaming call, decided by its adapter."""
    return for_path(path).streams(path, body)


def captures(path: str) -> bool:
    """An adapter claims this path as an LLM call beyond the exact set."""
    return any(p.captures_path(path) for p in PROVIDERS)


def by_name(name: str) -> Optional[Provider]:
    """The adapter whose record label matches (first wire wins)."""
    return next((p for p in PROVIDERS if p.name == name), None)
