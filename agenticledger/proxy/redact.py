"""
Capture-time data governance: redaction and capture levels.

Agentic Ledger captures full prompts and responses by default. For privacy-sensitive
or regulated deployments, two controls reduce what is stored (and traced/broadcast):

* **Capture level** (``AGENTICLEDGER_CAPTURE_LEVEL``):
    - ``full``     — store everything (default), with redaction applied if configured.
    - ``metadata`` — store only metrics/metadata (model, tokens, cost, latency, agent,
                     status); strip messages, system prompt, response content, and tools.

* **Redaction** (``AGENTICLEDGER_REDACT`` + ``AGENTICLEDGER_REDACT_PATTERNS``): replace PII /
  secrets in captured text with ``[REDACTED:<label>]`` before anything is persisted.

Crucially, these transform only the captured/stored copy — the agent always receives
the real, unmodified upstream response.
"""

import json
import logging
import re
from typing import Optional

from .stream import USAGE_OPTION_REFUSED_HINT

logger = logging.getLogger(__name__)

CAPTURE_FULL = "full"
CAPTURE_METADATA = "metadata"
CAPTURE_LEVELS = (CAPTURE_FULL, CAPTURE_METADATA)

# Built-in PII/secret patterns. Conservative — they err toward redacting.
_BUILTIN_PATTERNS = {
    "email":       r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    "ssn":         r"\b\d{3}-\d{2}-\d{4}\b",
    "credit_card": r"\b(?:\d[ -]?){13,16}\b",
    "ip":          r"\b\d{1,3}(?:\.\d{1,3}){3}\b",
    # Provider keys carry hyphens and underscores past the prefix (sk-ant-…,
    # sk-proj-…), GitHub has five token prefixes plus fine-grained PATs,
    # Google keys are AIza + 35, JWTs are three base64url segments, and a
    # bearer header keeps its scheme and loses only the credential.
    "api_key":     r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}\b|\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}\b|\bAKIA[0-9A-Z]{16}\b|"
                   r"\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b|"
                   r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b|\bAIza[0-9A-Za-z_-]{35}\b|"
                   r"\beyJ[A-Za-z0-9_-]{10,1000}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b|"
                   r"(?<=[Bb]earer )[A-Za-z0-9._~+/=-]{20,}",
}
BUILTIN_CATEGORIES = tuple(_BUILTIN_PATTERNS)
# In valid JSON: a whole string, or a whole number.
JSON_LITERAL = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|-?\d[\d.eE+-]*')


def is_card(text):
    """A payment card's number: the start and length a card network uses, and a right check digit.
    Without this, one long number in ten, such as a time in milliseconds, would pass for one."""
    digits = re.sub(r"\D", "", text)
    if not re.fullmatch(r"4\d{12}(?:\d{3})?|5[1-5]\d{14}|2[2-7]\d{14}|3[47]\d{13}|6(?:011|5\d\d)\d{12}", digits):
        return False
    doubled = [int(d) if i % 2 == 0 else sum(divmod(int(d) * 2, 10)) for i, d in enumerate(reversed(digits))]
    return sum(doubled) % 10 == 0


class Redactor:
    """Applies a set of regex patterns, replacing matches with ``[REDACTED:<label>]``."""

    def __init__(self, categories=(), custom_patterns=()) -> None:
        self._patterns: list[tuple[str, re.Pattern]] = []
        for cat in categories:
            if cat in _BUILTIN_PATTERNS:
                self._patterns.append((cat, re.compile(_BUILTIN_PATTERNS[cat])))
            else:
                logger.warning("Unknown redaction category %r — ignoring", cat)
        for label, pattern in custom_patterns:
            self._patterns.append((label, pattern if hasattr(pattern, "sub") else re.compile(pattern)))

    @property
    def enabled(self) -> bool:
        return bool(self._patterns)

    def redact_text(self, text):
        if not isinstance(text, str):
            return text
        for label, pattern in self._patterns:
            text = pattern.sub(lambda _, tag=label: f"[REDACTED:{tag}]", text)
        return text

    def scrub(self, value):
        """Recursively redact every string inside a nested dict/list structure."""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.scrub(v) for v in value]
        if isinstance(value, dict):
            return {k: self.scrub(v) for k, v in value.items()}
        return value


def build_redactor(redact_spec: str = "", patterns_spec: str = "") -> Optional[Redactor]:
    """Build a Redactor from env-style specs, or None if redaction is disabled.

    redact_spec: "all"/"1"/"on" for every built-in, or a comma list of categories.
    patterns_spec: optional JSON — a {label: regex} map or a list of regexes.
    """
    spec = (redact_spec or "").strip()
    categories: list[str] = []
    if spec.lower() not in ("", "off", "no", "false", "0"):
        if spec.lower() in ("1", "all", "true", "on", "yes"):
            categories = list(BUILTIN_CATEGORIES)
        else:
            categories = [c.strip() for c in spec.split(",") if c.strip()]

        if not categories or set(categories) - set(BUILTIN_CATEGORIES):
            raise ValueError("Unknown AGENTICLEDGER_REDACT category.")

    custom: list[tuple[str, re.Pattern]] = []
    pspec = (patterns_spec or "").strip()
    if pspec:
        try:
            data = json.loads(pspec)
            if not isinstance(data, (dict, list)):
                raise ValueError
            items = data.items() if isinstance(data, dict) else [
                (f"custom_{i}", p) for i, p in enumerate(data)
            ]
            for label, pattern in items:
                custom.append((label, re.compile(pattern)))
        except (TypeError, ValueError, re.error, OverflowError, RecursionError):
            raise ValueError("Invalid AGENTICLEDGER_REDACT_PATTERNS.") from None

    if not categories and not custom:
        return None
    return Redactor(categories, custom)


def normalize_capture_level(level: Optional[str]) -> str:
    level = (level or CAPTURE_FULL).strip().lower()
    if level not in CAPTURE_LEVELS:
        raise ValueError("AGENTICLEDGER_CAPTURE_LEVEL must be full or metadata.")
    return level


def apply_capture_policy(req, resp, level: str, redactor: Optional[Redactor]) -> None:
    """Mutate the canonical request/response in place per the capture policy.

    Only the captured copy is affected — never the response returned to the agent.
    """
    if level == CAPTURE_METADATA:
        # Keep metrics/metadata; drop all prompt/response content.
        req.messages = []
        req.tools = None
        req.system_prompt = None
        req.tool_results = None
        resp.content = None
        resp.tool_calls = None
        resp.thinking = None
        return

    if redactor is not None and redactor.enabled:
        req.messages = redactor.scrub(req.messages)
        if req.tools:
            req.tools = redactor.scrub(req.tools)
        if req.system_prompt:
            req.system_prompt = redactor.redact_text(req.system_prompt)
        if req.tool_results:
            req.tool_results = redactor.scrub(req.tool_results)
        if resp.content:
            resp.content = redactor.redact_text(resp.content)
        if resp.tool_calls:
            resp.tool_calls = redactor.scrub(resp.tool_calls)
        if resp.thinking:
            resp.thinking = redactor.redact_text(resp.thinking)


def apply_event_policy(events, level: str, redactor: Optional[Redactor]) -> None:
    """Hook details can include prompts and replies. OTLP attributes can
    include arbitrary text. Keep event IDs, names, outcomes and timing."""
    for event in events:
        for key in ("tool_input", "tool_response", "reason", "cwd", "detail"):
            value = event.get(key)
            if level == CAPTURE_METADATA:
                event[key] = None
            elif value and redactor is not None:
                # Decode escaped text and keep the stored detail valid JSON.
                event[key] = (json.dumps(redactor.scrub(json.loads(value))) if key == "detail"
                              else redactor.redact_text(value))


def captured_error(detail: Optional[str], level: str, redactor: Optional[Redactor]) -> Optional[str]:
    """Preserve the status categories used by reports. Provider error
    messages and span attributes can echo arbitrary request content."""
    if not detail:
        return detail
    if level == CAPTURE_METADATA:
        if detail == "output withheld by gateway":
            return detail  # fixed disposition with no user-supplied content
        if detail.startswith("budget_warning:") and "; stream_error:" in detail:
            return "budget_warning: omitted; stream_error: omitted"
        # The ledger's own fixed sentence survives: it carries no request
        # content and is the only explanation the reader gets.
        hint = USAGE_OPTION_REFUSED_HINT if USAGE_OPTION_REFUSED_HINT in detail else None
        category = detail.partition(":")[0]
        if category in {"transient", "probe", "upstream_unreachable", "budget_warning",
                        "partial", "blocked", "stream_error"}:
            return f"{category}: omitted. {hint}" if hint else f"{category}: omitted"
        return hint
    return redactor.redact_text(detail) if redactor else detail


def apply_tool_execution_policy(executions, level: str, redactor: Optional[Redactor]):
    """Apply the capture policy to derived tool-execution rows, in place.

    Tool arguments are prompt-shaped content (file bodies, queries, whatever
    the agent typed into a tool) and get the same treatment as messages:
    dropped at the metadata level, redacted at full level when a redactor is
    configured. Tool names, ids, timing and error flags are metadata and stay.
    Only the stored copy changes; the agent already made the real call.
    """
    for ex in executions or ():
        if "arguments" not in ex:
            continue
        if level == CAPTURE_METADATA:
            ex["arguments"] = None
        elif redactor is not None and redactor.enabled:
            ex["arguments"] = redactor.scrub(ex["arguments"])
    return executions
