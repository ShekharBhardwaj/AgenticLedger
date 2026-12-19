"""The managed chat contract and its side-effect-free policy simulator."""
import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .redact import BUILTIN_CATEGORIES, Redactor

Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.:@+-]{0,159}$")]
Text = Annotated[str, Field(min_length=1, max_length=32768)]
_INJECTION = re.compile(
    r"\b(?:ignore|disregard|override|forget) (?:all |the |your )*(?:previous|prior|system|above|original) "
    r"(?:instructions?|rules?|prompts?)\b|\b(?:reveal|print|repeat|show|leak) (?:your |the )?"
    r"(?:hidden |system |developer )+(?:prompt|message|instructions?)\b"
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)


class Message(Strict):
    role: Literal["system", "assistant", "user"]
    content: Text


class Chat(Strict):
    model: Name
    messages: list[Message] = Field(min_length=1, max_length=100)
    max_tokens: int = Field(default=512, ge=1, le=16384)
    temperature: float | None = Field(default=None, ge=0, le=1)
    stream: Literal[False] = False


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
