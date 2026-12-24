"""OpenAI chat-completions wire: also what LiteLLM, OpenRouter, LM Studio,
and most gateways speak. The registry's fallback adapter."""

import json
import re
from typing import Optional

from ..normalize import CanonicalRequest, CanonicalResponse
from .base import build_request, iter_sse_json, merge_usage, priced_response, sse_stream_error


def _engine_name(path: str) -> Optional[str]:
    """The model named in /engines/<model>/completions or .../chat/completions."""
    core = path.rstrip("/")
    for tail in ("/chat/completions", "/completions"):
        if core.endswith(tail):
            rest = core[:-len(tail)]
            at = rest.find("/engines/")
            if at != -1 and len(rest) > at + 9:
                return rest[at + 9:]
    return None


def openai_usage(usage: dict, *, responses: bool = False) -> dict:
    """Reasoning is part of output, cached input is part of prompt tokens."""
    input_key, output_key = (("input_tokens", "output_tokens") if responses
                             else ("prompt_tokens", "completion_tokens"))
    inputs = usage.get(input_key + "_details") or {}
    outputs = usage.get(output_key + "_details") or {}
    creation = usage.get("cache_creation")
    return {
        "tokens_in": usage.get(input_key), "tokens_out": usage.get(output_key),
        "reasoning_tokens": outputs.get("reasoning_tokens"),
        "cache_read_tokens": inputs.get("cached_tokens", usage.get("cache_read_input_tokens")),
        "cache_write_tokens": inputs.get("cache_write_tokens", usage.get("cache_creation_input_tokens")),
        "cache_write_1h_tokens": creation.get("ephemeral_1h_input_tokens") if isinstance(creation, dict) else None,
    }


def with_stream_usage(body: dict) -> dict:
    """Ask for the final usage event when the client left the choice open.

    An explicit include_usage (true or false) and a stream_options value
    that is not an object are the client's own words and go out unchanged.
    Returns the same object when nothing was added.
    """
    options = body.get("stream_options")
    if options is None:
        options = {}
    if not isinstance(options, dict) or "include_usage" in options:
        return body
    return dict(body, stream_options=dict(options, include_usage=True))


def stream_usage_mode(value) -> str:
    """The stream_usage setting as one of on, keep, off.

    on: ask for usage and keep the extra event out of the client's stream.
    keep: ask, and relay the stream untouched (for an upstream that sends
    the usage event whether asked or not, where clients already read it).
    off: send every request exactly as the client wrote it."""
    if isinstance(value, bool):
        return "on" if value else "off"
    text = str(value if value is not None else "on").strip().lower()
    if text in ("0", "false", "no", "off"):
        return "off"
    return "keep" if text == "keep" else "on"


# A line ends with CRLF, LF or CR.
_LINE_END = re.compile(rb"\r\n|\n|\r")


def _usage_only_line(line: bytes) -> bool:
    """The data line include_usage adds: no choices, only the usage totals."""
    if not line.startswith(b"data:") or b'"usage"' not in line:
        return False
    try:
        chunk = json.loads(line[5:])
    except (ValueError, RecursionError):
        return False
    return (isinstance(chunk, dict) and chunk.get("choices") == []
            and isinstance(chunk.get("usage"), dict))


class UsageChunkFilter:
    """Remove the usage-only event from a relayed chat stream.

    Used only when the ledger asked for usage itself: the client did not
    request that event, and code that reads choices[0] on every chunk would
    fail on it. The stream is judged line by line, so every complete line is
    relayed at once, also from an upstream that puts no blank line between
    events. Only an unfinished line is held until its end arrives. The usage
    line goes, with the blank line that closes its event. Every other byte
    passes through unchanged.
    """

    _GIVE_UP = 1024 * 1024  # a line this large is not a usage event

    def __init__(self) -> None:
        self._pending = bytearray()
        self._passthrough = False
        self._dropped = False   # the last line was the usage line
        self._scanned = 0       # bytes of the unfinished line already searched

    def feed(self, chunk: bytes) -> bytes:
        if self._passthrough:
            return chunk
        self._pending.extend(chunk)
        out = bytearray()
        pos = 0
        # The unfinished line was searched on earlier calls: start where
        # that stopped, so a long line arriving in pieces is read once.
        scan, self._scanned = self._scanned, 0
        while True:
            match = _LINE_END.search(self._pending, max(pos, scan))
            # A trailing CR may be half of a CRLF still in flight.
            if not match or (match.group() == b"\r" and match.end() == len(self._pending)):
                break
            body = bytes(self._pending[pos:match.start()])
            line = bytes(self._pending[pos:match.end()])
            pos = match.end()
            if self._dropped:
                self._dropped = False
                if not body:
                    continue
            if _usage_only_line(body):
                self._dropped = True
                continue
            out.extend(line)
        del self._pending[:pos]
        if len(self._pending) > self._GIVE_UP:
            self._passthrough = True
            out.extend(self._pending)
            self._pending.clear()
        # Step back one byte: a trailing CR is searched again with what follows.
        self._scanned = max(len(self._pending) - 1, 0)
        return bytes(out)

    def flush(self) -> bytes:
        """The stream ended: release what is left, unless it belongs to the usage event."""
        rest = bytes(self._pending)
        self._pending.clear()
        body = rest.rstrip(b"\r\n")
        if _usage_only_line(body) or (self._dropped and not body):
            return b""
        return rest


class OpenAIProvider:
    name = "openai"
    wire = "openai-chat"
    attribution_story = (
        "Tags ride the inbound URL (/r/<run>/<iter>/v1/...) and the "
        "x-agenticledger-* headers; both are stripped before forwarding. "
        "No signing. The body goes out as sent, with one exception: a streamed "
        "chat request that does not say whether it wants usage is sent with "
        "stream_options.include_usage, and the extra usage event is kept out "
        "of the client's stream."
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
        # /engines/<model>/chat/completions names the model in the address,
        # and the body may leave it out. Limits are judged on this name.
        # A gateway runs the model in the address when the two disagree.
        named = _engine_name(f"/{path}")
        return named if named else body.get("model", "unknown")

    def matches_response(self, body: dict) -> bool:
        return True  # fallback: choices, or nothing recognizable

    def matches_stream(self, first_chunk: Optional[dict]) -> bool:
        return True  # fallback

    def upstream_default(self) -> Optional[str]:
        return "https://api.openai.com"

    def normalize_request(self, body: dict, path: str) -> CanonicalRequest:
        model = self._model_id(body, path)
        messages = list(body.get("messages", []))
        if not messages and body.get("prompt") is not None:
            # A text completion (/completions): the prompt is what was asked.
            prompt = body["prompt"]
            messages = [{"role": "user", "content": p if isinstance(p, str) else json.dumps(p)}
                        for p in (prompt if isinstance(prompt, list) and all(isinstance(x, str) for x in prompt)
                                  else [prompt])]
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
