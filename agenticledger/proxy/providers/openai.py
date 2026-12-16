"""OpenAI chat-completions wire: also what LiteLLM, OpenRouter, LM Studio,
and most gateways speak. The registry's fallback adapter."""

from typing import Optional

from ..normalize import CanonicalRequest, CanonicalResponse
from .base import build_request, iter_sse_json, merge_usage, priced_response, sse_stream_error


def openai_usage(usage: dict, *, responses: bool = False) -> dict:
    """Reasoning is part of output, cached input is part of prompt tokens."""
    input_key, output_key = (("input_tokens", "output_tokens") if responses
                             else ("prompt_tokens", "completion_tokens"))
    inputs = usage.get(input_key + "_details") or {}
    outputs = usage.get(output_key + "_details") or {}
    return {
        "tokens_in": usage.get(input_key), "tokens_out": usage.get(output_key),
        "reasoning_tokens": outputs.get("reasoning_tokens"),
        "cache_read_tokens": inputs.get("cached_tokens", usage.get("cache_read_input_tokens")),
        "cache_write_tokens": inputs.get("cache_write_tokens", usage.get("cache_creation_input_tokens")),
    }



class OpenAIProvider:
    name = "openai"
    wire = "openai-chat"
    attribution_story = (
        "Tags ride the inbound URL (/r/<run>/<iter>/v1/...) and the "
        "x-agenticledger-* headers; both are stripped before forwarding. "
        "No signing, no body changes: the outbound request is the inbound one."
    )

    def matches_path(self, path: str) -> bool:
        return True  # fallback: anything the other adapters did not claim

    binary_stream = False

    def streams(self, path: str, body: dict) -> bool:
        return bool(body.get("stream"))

    def stream_error(self, raw: bytes) -> Optional[str]:
        return sse_stream_error(raw)

    def captures_path(self, path: str) -> bool:
        return False  # the exact LLM-path set decides for this wire

    def _model_id(self, body: dict, path: str) -> str:
        return body.get("model", "unknown")

    def matches_response(self, body: dict) -> bool:
        return True  # fallback: choices, or nothing recognizable

    def matches_stream(self, first_chunk: Optional[dict]) -> bool:
        return True  # fallback

    def upstream_default(self) -> Optional[str]:
        return "https://api.openai.com"

    def normalize_request(self, body: dict, path: str) -> CanonicalRequest:
        model = self._model_id(body, path)
        messages = list(body.get("messages", []))
        system_prompt: Optional[str] = None
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "system":
                content = msg.get("content", "")
                if isinstance(content, str):
                    system_prompt = content
                break
        tools: Optional[list[dict]] = body.get("tools") or body.get("functions") or None
        return build_request(messages=messages, model=model, provider=self.name,
                             system_prompt=system_prompt, body=body, tools=tools)

    def normalize_response(self, body: dict, latency_ms: float, model_id: str) -> CanonicalResponse:
        choices = body.get("choices")
        choice = choices[0] if choices else {}
        msg = choice.get("message") or {}
        content = msg.get("content", choice.get("text"))

        raw_tcs = msg.get("tool_calls") or []
        tool_calls: Optional[list[dict]] = [
            {
                "id": tc.get("id"),
                "name": tc["function"]["name"],
                "arguments": tc["function"]["arguments"],
            }
            for tc in raw_tcs
        ] or None

        usage = body.get("usage") or {}
        return priced_response(
            model_id, body.get("model"), self.name, usage,
            content=content, tool_calls=tool_calls, stop_reason=choice.get("finish_reason"),
            latency_ms=latency_ms, **openai_usage(usage),
        )

    def reconstruct_stream(self, raw: bytes, latency_ms: float, model_id: str) -> CanonicalResponse:
        text = raw.decode("utf-8", errors="replace")
        text_parts: list[str] = []
        tool_calls: dict[int, dict] = {}  # index → {id, name, arguments}
        stop_reason: Optional[str] = None
        usage: dict = {}
        response_model: Optional[str] = None

        for chunk in iter_sse_json(text):
            # Azure deployments can report the model on a content chunk
            # and send usage alone in the final event.
            if not response_model and chunk.get("model"):
                response_model = chunk["model"]
            choices = chunk.get("choices", [])
            if choices:
                choice = choices[0]
                delta = choice.get("delta") or {}

                if content := delta.get("content") or choice.get("text"):
                    text_parts.append(content)

                if choice.get("finish_reason"):
                    stop_reason = choice["finish_reason"]

                for tc_delta in delta.get("tool_calls") or []:
                    idx = tc_delta.get("index", 0)
                    if idx not in tool_calls:
                        tool_calls[idx] = {"id": None, "name": None, "arguments": ""}
                    if tc_delta.get("id"):
                        tool_calls[idx]["id"] = tc_delta["id"]
                    fn = tc_delta.get("function", {})
                    if fn.get("name"):
                        tool_calls[idx]["name"] = fn["name"]
                    if fn.get("arguments"):
                        tool_calls[idx]["arguments"] += fn["arguments"]

            merge_usage(usage, chunk.get("usage"))

        return priced_response(
            model_id, response_model, self.name, usage,
            content="".join(text_parts) or None,
            tool_calls=list(tool_calls.values()) or None,
            stop_reason=stop_reason, latency_ms=latency_ms, **openai_usage(usage),
        )
