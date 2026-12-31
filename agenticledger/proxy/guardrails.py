"""The managed chat contract and its side-effect-free policy simulator."""
import json
import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .redact import BUILTIN_CATEGORIES, JSON_LITERAL, Redactor, is_card

Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.:@+-]{0,159}$")]
Text = Annotated[str, Field(min_length=1, max_length=32768)]
_INJECTION = re.compile(
    r"\b(?:ignore|disregard|override|forget) (?:all |the |your )*(?:previous|prior|system|above|original) "
    r"(?:instructions?|rules?|prompts?)\b|\b(?:reveal|print|repeat|show|leak) (?:your |the )?"
    r"(?:hidden |system |developer )+(?:prompt|message|instructions?)\b"
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)


ToolName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
CallId = Annotated[str, Field(min_length=1, max_length=256)]


class Function(Strict):
    name: ToolName
    description: str | None = Field(default=None, max_length=16384)
    parameters: dict | None = None
    strict: bool | None = None


class Tool(Strict):
    type: Literal["function"]
    function: Function


class Asked(Strict):
    name: ToolName
    arguments: str = Field(max_length=131072)

    @field_validator("arguments")
    @classmethod
    def _object(cls, value):
        if not isinstance(json.loads(value or "{}"), dict):
            raise ValueError("Arguments are a JSON object.")
        return value or "{}"


class ToolCall(Strict):
    id: CallId
    type: Literal["function"] = "function"
    function: Asked


class Chosen(Strict):
    name: ToolName


class Choice(Strict):
    type: Literal["function"]
    function: Chosen


class StreamOptions(Strict):
    include_usage: bool = False


class Message(Strict):
    role: Literal["system", "assistant", "user", "tool"]
    content: str = Field(default="", max_length=32768)
    tool_calls: list[ToolCall] | None = Field(default=None, min_length=1, max_length=64)
    tool_call_id: CallId | None = None

    @field_validator("content", mode="before")
    @classmethod
    def _text(cls, value):
        """Clients send text whole, as parts, or as null beside a tool call."""
        if value is None:
            return ""
        if isinstance(value, list) and all(isinstance(p, dict) and p.keys() == {"type", "text"}
                                           and p["type"] == "text" and isinstance(p["text"], str) for p in value):
            return "".join(p["text"] for p in value)
        return value

    @model_validator(mode="after")
    def _shape(self):
        if ((self.tool_calls and self.role != "assistant") or bool(self.tool_call_id) != (self.role == "tool")
                or (not self.content.strip() and self.role != "tool" and not self.tool_calls)):
            raise ValueError("Unexpected message.")
        self.content.encode()
        return self


class Chat(Strict):
    model: Name
    messages: list[Message] = Field(min_length=1, max_length=1000)
    max_tokens: int = Field(default=512, ge=1, le=16384)
    temperature: float | None = Field(default=None, ge=0, le=1)
    tools: list[Tool] | None = Field(default=None, min_length=1, max_length=128)
    tool_choice: Literal["auto", "none", "required"] | Choice | None = None
    parallel_tool_calls: bool | None = None
    stream: bool = False
    stream_options: StreamOptions | None = None

    @field_validator("tools", mode="before")
    @classmethod
    def _none(cls, value):
        return None if value == [] else value

    @model_validator(mode="after")
    def _conversation(self):
        """One optional system message, then turns that alternate, ending where a model can answer. Each tool
        call gets exactly one result before the conversation goes on."""
        waiting, before = set(), None
        for i, m in enumerate(self.messages):
            if m.role == "system":
                if i:
                    raise ValueError("The system message comes first.")
                continue
            if m.role == "tool":
                if m.tool_call_id not in waiting:
                    raise ValueError("A tool result needs its call.")
                waiting.remove(m.tool_call_id)
            elif waiting or m.role == ("user" if before == "user" else "assistant" if before == "assistant"
                                       else None):
                raise ValueError("Turns alternate.")
            elif m.tool_calls:
                waiting = {call.id for call in m.tool_calls}
                if len(waiting) != len(m.tool_calls):
                    raise ValueError("Tool calls need their own IDs.")
            before = m.role
        if waiting or before not in ("user", "tool"):
            raise ValueError("The conversation ends with the user or a tool result.")
        names = [t.function.name for t in self.tools or []]
        chosen = self.tool_choice.function.name if isinstance(self.tool_choice, Choice) else None
        if len(set(names)) != len(names) or (self.tool_choice and not names) or (chosen and chosen not in names):
            raise ValueError("Name each tool once, and choose one that is offered.")
        return self


class Rules(Strict):
    sensitive: Literal["mask", "block", "allow"] = "mask"
    categories: list[str] = Field(default_factory=lambda: list(BUILTIN_CATEGORIES))
    block_injection: bool = True
    deny_input: list[Text] = Field(default_factory=list, max_length=100)
    deny_output: list[Text] = Field(default_factory=list, max_length=100)


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


class Guard:
    def __init__(self, rules):
        self.rules = rules
        if set(rules.categories) - set(BUILTIN_CATEGORIES):
            raise ValueError("Unknown sensitive data category.")
        self.terms = {"input": [normalize(t) for t in rules.deny_input],
                      "output": [normalize(t) for t in rules.deny_output]}
        if "" in self.terms["input"] or "" in self.terms["output"]:
            raise ValueError("Blocked terms cannot be blank.")
        self.redactor = Redactor(rules.categories, [("virtual_key", r"\bagla?_[\w-]{20,}")])

    def inspect_json(self, value, direction):
        """The same rules for valid JSON, applied to what its strings say and not to how they are written."""
        found = "allowed"

        def check(match):
            nonlocal found
            raw = match[0]
            if raw[0] != '"' and not is_card(raw):
                # A long number, such as a time, is not a card. It can still be a blocked term.
                if any(term in raw for term in self.terms[direction]):
                    found = "blocked term"
                return raw
            reason, text = self.inspect(json.loads(raw) if raw[0] == '"' else raw, direction)
            if reason != "allowed" and found in ("allowed", "masked"):
                found = reason
            return json.dumps(text) if reason == "masked" else raw
        text = JSON_LITERAL.sub(check, value)
        return (found, text) if found in ("allowed", "masked") else (found, "")

    def inspect(self, text, direction):
        normalized = normalize(text)
        if any(term in normalized for term in self.terms[direction]):
            return "blocked term", ""
        if direction == "input" and self.rules.block_injection and _INJECTION.search(normalized):
            return "possible prompt injection", ""
        if self.rules.sensitive != "allow":
            masked = self.redactor.redact_text(text)
            if masked != text:
                return ("sensitive data", "") if self.rules.sensitive == "block" else ("masked", masked)
        return "allowed", text
