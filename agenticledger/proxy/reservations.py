"""
Admission-time budget reservations (#124): the wall holds under concurrency.

Budget and run-ceiling checks read RECORDED spend. Concurrent in-flight
calls each saw the same remaining room and all passed, so a burst could
overshoot a cap by about concurrency times one call's cost. A reservation
is an estimate held from admission until the real cost is recorded (or the
call fails, is dropped, or is refused), so concurrent callers see each
other.

Semantics, decided 2026-09-26:

* recorded spend plus in-flight reservations is compared against the cap;
  the one call that crosses the line still goes through, exactly as a
  single caller always did, so overshoot is bounded to one call's cost;
* the estimate is the request text at four chars per token (the cache
  audit's stated method) plus the request's max_tokens (a conservative
  default when absent), priced like any call. Over-reserving is the safe
  direction; the record corrects it the moment the real cost lands;
* a successful call whose provider reported no usage has no real cost to
  land. It is booked as an estimate from the request plus the text that
  actually came back, never above its reservation, in budget_estimate_usd
  (never in cost_usd), so the call still counts toward every wall;
* an unpriced model reserves nothing and is not counted, as before. The
  policy is stated on the settings page, and
  AGENTICLEDGER_BUDGET_UNPRICED=refuse turns such calls away instead.

The default ledger is per process. Shared mode adds transactional leases
in governance_store and signals their release through the same reservation.
"""

import asyncio
import json
from dataclasses import dataclass, field
from typing import Optional

from .pricing import compute_cost

_CHARS_PER_TOKEN = 4              # the cache audit's stated estimate method
DEFAULT_MAX_OUTPUT_TOKENS = 1024  # when the request names no max_tokens

# ("session", id) | ("agent", name) | ("user", id) | ("team", name)
# | ("daily", "*") | ("run", id)
Key = tuple[str, str]


@dataclass
class Reservation:
    """What one in-flight call holds. Released exactly once, from any path."""

    ledger: "ReservationLedger"
    amount: float
    keys: list[Key] = field(default_factory=list)
    released: bool = False
    shared_done: Optional[asyncio.Event] = None

    def release(self) -> None:
        self.ledger.release(self)


class ReservationLedger:
    """In-flight reservations per budget key.

    One event loop, one process: a compare followed by take() with no await
    between them is atomic, which is the whole guarantee.
    """

    def __init__(self) -> None:
        self._held: dict[Key, float] = {}
        self._reading: dict[Key, set] = {}

    async def read_spend(self, key: Key, lookup, *args) -> float:
        """Retry a stale DB snapshot if a hold cleared during the read.

        A capture can commit after SELECT takes its snapshot and release its
        hold before SELECT returns. In that case neither the snapshot nor
        the remaining holds includes the call. Track only active reads.
        """
        while True:
            readers = self._reading.setdefault(key, set())
            token = object()
            readers.add(token)
            try:
                spent = await lookup(*args)
                if self._reading.get(key) is readers:
                    return spent
            finally:
                readers.remove(token)
                if not readers and self._reading.get(key) is readers:
                    self._reading.pop(key)


    def held(self, key: Key) -> float:
        return self._held.get(key, 0.0)

    def take(self, reservation: Reservation, key: Key) -> None:
        """Hold the reservation's amount against one more key."""
        if reservation.amount:
            self._held[key] = self.held(key) + reservation.amount
        reservation.keys.append(key)

    def release(self, reservation: Optional[Reservation]) -> None:
        if reservation is None or reservation.released:
            return
        reservation.released = True
        if reservation.shared_done:
            reservation.shared_done.set()
        for key in reservation.keys:
            self._reading.pop(key, None)
            left = self.held(key) - reservation.amount
            if left <= 1e-12:
                self._held.pop(key, None)
            else:
                self._held[key] = left

    def empty(self) -> bool:
        return not self._held


def release_reservation(reservation: Optional[Reservation]) -> None:
    """Idempotent release for every exit path that might still hold one."""
    if reservation is not None:
        reservation.release()


# An image, audio clip or file sent inside the request as base64 counts as
# this many tokens, whatever its size. Its characters are not prompt text:
# counted at four per token, one picture would be booked at hundreds of
# times its real cost.
INLINE_ATTACHMENT_TOKENS = 1000
_BASE64_KEYS = ("data", "file_data", "image_url", "url")
_MIN_BASE64_CHARS = 512


def _is_inline_attachment(key, value: str) -> bool:
    head = value[:_MIN_BASE64_CHARS]
    # Base64 has no spaces. Prose that merely starts like a data URL is text.
    if value.startswith("data:") and ";base64," in value[:200]:
        return not any(c.isspace() for c in head)
    return (key in _BASE64_KEYS and len(value) >= _MIN_BASE64_CHARS
            and " " not in value[:_MIN_BASE64_CHARS] and not value.startswith(("http:", "https:")))


# A character outside ASCII counts as six, the length json.dumps gives it.
# Such text runs near one token per character, so four characters per token
# would reserve a quarter of its size. Six keeps the figure on the high side.
_NON_ASCII_CHARS = 6


def _weighted_len(text: str) -> int:
    if text.isascii():
        return len(text)
    plain = len(text.encode("ascii", "ignore"))
    return plain + (len(text) - plain) * _NON_ASCII_CHARS


def _positive_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == value and value > 0)


def _text_chars(value, key=None) -> tuple[int, int]:
    """(characters of text, inline attachments) in a JSON-like value. The
    character count matches len(json.dumps(value)) closely enough for an
    estimate at four characters per token."""
    if isinstance(value, str):
        if _is_inline_attachment(key, value):
            return 0, 1
        return _weighted_len(value) + 2, 0
    if isinstance(value, dict):
        chars = attachments = 0
        for name, item in value.items():
            c, a = _text_chars(item, name)
            chars += c + len(str(name)) + 4
            attachments += a
        return chars + 2, attachments
    if isinstance(value, (list, tuple)):
        chars = attachments = 0
        for item in value:
            c, a = _text_chars(item, key)
            chars += c + 2
            attachments += a
        return chars + 2, attachments
    return len(str(value)), 0


def estimate_input_tokens(req) -> int:
    """Request size at four characters per token: messages, system prompt,
    tools. An inline base64 attachment counts INLINE_ATTACHMENT_TOKENS."""
    chars, attachments = _text_chars(req.messages or [])
    chars += _weighted_len(req.system_prompt or "")
    if req.tools:
        chars += len(json.dumps(req.tools, default=str))
    return chars // _CHARS_PER_TOKEN + attachments * INLINE_ATTACHMENT_TOKENS


def estimate_call_cost(req) -> Optional[float]:
    """Pre-call cost estimate for a canonical request, or None when the model
    has no price (the packs decide; an unknown model cannot be counted)."""
    try:
        # A max_tokens that is not a positive number (some servers take -1
        # as "no limit") says nothing about size: use the default instead.
        tokens_out = (req.max_tokens if _positive_number(req.max_tokens)
                      else DEFAULT_MAX_OUTPUT_TOKENS)
        cost = compute_cost(req.model_id, estimate_input_tokens(req), tokens_out,
                            provider=req.provider or "")
    except Exception:
        return None
    return None if cost is None else max(cost, 0.0)


def estimate_missing_usage_cost(req, resp, cap: float) -> Optional[float]:
    """Budget estimate for a finished call whose provider reported no usage.

    Input is the request size, the same figure the reservation used. Output
    is the text that actually came back (answer, visible thinking and tool
    calls) at four characters per token, rounded up. Priced with the normal
    table and never above `cap`, the amount reserved for the call. Hidden
    reasoning tokens are not visible here, so the real charge can be higher.
    None when the model has no price.
    """
    try:
        chars = _weighted_len(resp.content or "") + _weighted_len(resp.thinking or "")
        if resp.tool_calls:
            chars += len(json.dumps(resp.tool_calls, default=str))
        tokens_out = -(-chars // _CHARS_PER_TOKEN)
        cost = compute_cost(req.model_id, estimate_input_tokens(req), tokens_out,
                            provider=req.provider or "")
    except Exception:
        return None
    return None if cost is None else max(min(cost, cap), 0.0)
