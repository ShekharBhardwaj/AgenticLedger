"""Keeps secrets on this side of the relay, without breaking the agent that uses them.

A coding agent that reads a file sends what it read to the model provider,
keys included. Here each secret in an outgoing model call is replaced by a
stand-in such as AGL_API_KEY_9f3a2c1b7d04. The provider only ever sees the
stand-in. When the model writes it back, in an answer or in a tool call,
streamed or not, the agent receives the real value again, so its edits and
commands still work.

Nothing is stored on disk to do this. An agent sends its whole conversation with
every call, so the secrets a stand-in can stand for are in the same request. Where
the provider keeps the conversation and is told only its ID, what its stand-ins
stand for is remembered in memory, for the caller that sent it and no other.
A stand-in is a keyed hash: the same secret always gets the same one, which
keeps the provider's prompt cache valid, and it cannot be guessed back.

The same settings can look over what agents send to tools and what tools
answer. Everything is decided here, on this machine, by patterns.
"""
import copy
import hashlib
import hmac
import json
import re
import secrets
from collections import Counter, OrderedDict

from .auth import secret_env
from .guardrails import _INJECTION, normalize
from .redact import _BUILTIN_PATTERNS, JSON_LITERAL, is_card

# A whole key, or the lines of one that was cut off before its end. Neither form ever looks at a text twice.
PRIVATE_KEY = (r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
               r"(?:[^-]*(?:-(?!----)[^-]*)*-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----"
               r"|(?:(?:\s|\\[nrt])+[A-Za-z0-9+/=]{40,})+(?:(?:\s|\\[nrt])+[A-Za-z0-9+/=]+)?)")
_BLANK_LINE = re.compile(rb"\r?\n\r?\n")
_STAND_IN = re.compile(r"AGL_[A-Z0-9_]+_[0-9a-f]{12}")
CATEGORIES = {**_BUILTIN_PATTERNS, "private_key": PRIVATE_KEY}
DEFAULT = ("api_key", "private_key", "credit_card", "ssn")
_SETTINGS = {"mode", "sensitive", "categories", "patterns", "restore", "deny", "tool_results", "tool_arguments",
             "injection"}
# Parts of a model call that are the protocol's own, or are signed or encoded: a change would break the call.
_PROTOCOL = {"signature", "thinking", "data", "bytes", "id", "call_id", "tool_use_id", "tool_call_id", "item_id",
             "model", "type", "role", "encrypted_content", "media_type", "mimeType", "mime_type", "file_id",
             "thoughtSignature", "prompt_cache_key", "previous_response_id", "file_data", "blob", "status", "finish_reason"}
# Free-form values an agent or a tool wrote. Every string inside them is looked at, whatever its key.
_FREE = {"structuredContent", "input", "args", "arguments", "response", "json", "parameters"}
_CACHED_CHARS = 32 * 1024 * 1024


class Blocked(Exception):
    """The request holds something that must not go out. Its text names the kind, never the value."""

    @property
    def message(self):
        """Written for the caller: which kind of value was found, never the value."""
        return self.args[0]


def _dump(value):
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    except UnicodeEncodeError:      # half of a character, which only the escaped form can carry
        return json.dumps(value, separators=(",", ":")).encode()


def _after_escape(pattern):
    """The same pattern, for text in which a new line is written as a backslash and an n. That n belongs to
    no word, so what follows it starts one."""
    return re.sub(r"(^|\|)\\b", lambda m: m[1] + r"(?:\b|(?<=\\[nrtbf]))", pattern)


def _escaped(text):
    return json.dumps(text, ensure_ascii=False)[1:-1]


def _unescaped(text):
    try:
        return json.loads(f'"{text}"')
    except ValueError:
        return text


class Shield:
    def __init__(self, config=None):
        if isinstance(config, str):
            config = json.loads(config)
        config = {} if config is None else config
        if not isinstance(config, dict) or config.keys() - _SETTINGS:
            raise ValueError("[guardrails] takes " + ", ".join(sorted(_SETTINGS)) + ".")
        choices = {"mode": ("enforce", "observe", "off"), "sensitive": ("mask", "block", "allow"),
                   "tool_results": ("mask", "block", "allow"), "tool_arguments": ("allow", "block"),
                   "injection": ("flag", "block", "off")}
        defaults = {"mode": "enforce" if config else "off", **{k: v[0] for k, v in choices.items() if k != "mode"}}
        for name, allowed in choices.items():
            value = config.get(name, defaults[name])
            if value not in allowed:
                raise ValueError(f"[guardrails] {name} is one of: {', '.join(allowed)}.")
            setattr(self, name, value)
        self.restore = config.get("restore", True)
        categories, patterns, deny = config.get("categories", list(DEFAULT)), config.get("patterns", {}), config.get("deny", [])
        if type(self.restore) is not bool:
            raise ValueError("[guardrails] restore is true or false.")
        if not isinstance(categories, list) or set(map(str, categories)) - CATEGORIES.keys():
            raise ValueError("[guardrails] categories are: " + ", ".join(CATEGORIES) + ".")
        if (not isinstance(patterns, dict)
                or not all(re.fullmatch(r"[a-z][a-z0-9_]{0,31}", k) and isinstance(v, str) for k, v in patterns.items())):
            raise ValueError("[guardrails] patterns is a table of lowercase names and regular expressions.")
        if not isinstance(deny, list) or not all(isinstance(term, str) and normalize(term) for term in deny):
            raise ValueError("[guardrails] deny is a list of terms.")
        try:
            chosen = [(c, CATEGORIES[c]) for c in categories] + list(patterns.items())
            self.patterns = [(label, re.compile(pattern)) for label, pattern in chosen]
            self.escaped_patterns = [(label, re.compile(_after_escape(pattern))) for label, pattern in chosen]
        except re.error as error:
            raise ValueError(f"[guardrails] a pattern is not a valid regular expression: {error}") from None
        if any(pattern.search("") for _, pattern in self.patterns):
            raise ValueError("[guardrails] a pattern matches empty text, so it would match everywhere.")
        self.deny = [normalize(term) for term in deny]
        self.key = (secret_env("AGENTICLEDGER_GUARDRAIL_KEY") or secrets.token_hex(32)).encode()
        self.seen, self.size = OrderedDict(), 0     # long texts already looked at: a history repeats at every call
        self.kept = OrderedDict()                   # what stands for what in conversations a provider keeps
        self.told = OrderedDict()                   # what the audit trail already says
        self.counts = Counter()

    @property
    def active(self):
        return self.mode != "off"

    def summary(self):
        return {"mode": self.mode, "sensitive": self.sensitive, "restore": self.restore,
                "kinds": [label for label, _ in self.patterns], "deny_terms": len(self.deny),
                "tool_results": self.tool_results, "tool_arguments": self.tool_arguments, "injection": self.injection,
                "counts": dict(self.counts)}

    def stand_in(self, label, value):
        digest = hmac.new(self.key, value.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:12]
        return f"AGL_{label.upper()}_{digest}"

    def _scan(self, text, escaped):
        """The text with stand-ins, what each stands for, and whether a denied term is in it."""
        if "\\" in text or escaped:
            # JSON inside text: each of its strings is looked at the way it reads, not the way it is written.
            try:
                if text.lstrip()[:1] in ("{", "[") and isinstance(json.loads(text), (dict, list)):
                    return self._literals(text)
            except (ValueError, RecursionError):
                pass
        found = {}
        for label, pattern in self.escaped_patterns if "\\" in text else self.patterns:
            spans = [m.span() for m in _STAND_IN.finditer(text)] if "AGL_" in text else []

            def swap(match, label=label, spans=spans):
                value, before = match[0], ""
                if match.start() and match.string[match.start() - 1] == "\\" and value[0] in "nrtbf":
                    before, value = value[0], value[1:]     # the letter belongs to an escape such as \\n
                touched = [s for s in spans if s[0] < match.end() and match.start() < s[1]]
                if (not value or (label == "credit_card" and not is_card(value)) or any(
                        s[0] < match.start() or s[1] > match.end() or s == match.span() for s in touched)):
                    return match[0]
                value = _STAND_IN.sub(lambda own: found.get(own[0], own[0]), value)
                value = _unescaped(value) if escaped else value
                name = self.stand_in(label, value)
                found[name] = value
                return before + name
            text = pattern.sub(swap, text)
        denied = bool(self.deny) and any(term in normalize(text) for term in self.deny)
        return text, found, denied

    def _literals(self, text):
        found, denied = {}, False

        def swap(match):
            nonlocal denied
            raw = match[0]
            quoted = raw[0] == '"'
            new, more, bad = self._scan(json.loads(raw) if quoted else raw, False)
            denied |= bad
            found.update(more)
            return json.dumps(new, ensure_ascii=False) if more else raw
        new = JSON_LITERAL.sub(swap, text)
        return new, found, denied or (bool(self.deny) and any(term in normalize(text) for term in self.deny))

    def scan(self, text, escaped=False):
        if len(text) < 256:
            return self._scan(text, escaped)
        key = (hashlib.sha256(text.encode("utf-8", "replace")).digest(), escaped)
        if key in self.seen:
            self.seen.move_to_end(key)
            return self.seen[key]
        result = self.seen[key] = self._scan(text, escaped)
        self.size += len(text)
        while self.size > _CACHED_CHARS and len(self.seen) > 1:
            _, (old, *_) = self.seen.popitem(last=False)
            self.size -= min(self.size, len(old))
        return result

    def _walk(self, value, found, denied, free=False, key=None):
        if isinstance(value, str):
            if key in _PROTOCOL and not free:
                return value
            # A tool call's arguments travel as JSON inside a string.
            new, more, bad = self.scan(value, escaped=key == "arguments" and not free)
            found.update(more)
            denied[0] |= bad
            return new
        if isinstance(value, list):
            return [self._walk(inner, found, denied, free, key) for inner in value]
        if isinstance(value, dict):
            # Signed thinking and encoded media are passed on exactly as they came.
            if not free and value.get("type") in ("thinking", "redacted_thinking"):
                return value
            # A tool's own definition says what its input looks like. It holds no input.
            plain = value.get("type") == "text"       # a document's own text also travels as "data"
            return {(self._walk(k, found, denied, True) if free else k):
                    self._walk(v, found, denied, free or (k in _FREE and isinstance(v, dict)) or (plain and k == "data"), k)
                    for k, v in value.items()}
        return value

    def outgoing(self, body):
        """A model call on its way to a provider: the body to send, and what its stand-ins stand for.

        Raises Blocked when the settings say it must not go out.
        """
        found, denied = {}, [False]
        new = self._walk(body, found, denied)
        for name in found:
            self.counts["model:" + name.rsplit("_", 1)[0][4:].lower()] += 1
        if self.mode == "observe":
            return body, found
        if denied[0]:
            self.counts["model:denied_term"] += 1
            raise Blocked("The request holds a term that is not allowed to leave.")
        if found and self.sensitive == "block":
            raise Blocked("The request holds " + ", ".join(sorted({n.rsplit("_", 1)[0][4:].lower() for n in found}))
                          + ", which is not allowed to leave.")
        return (new, found) if found and self.sensitive == "mask" else (body, found if self.sensitive != "allow" else {})

    def conversation(self, scope, identifier, found=None):
        """What the stand-ins of a conversation the provider keeps stand for. With `found`, remember it."""
        if not isinstance(identifier, str):
            return {}
        key = hashlib.sha256(json.dumps([scope, identifier]).encode()).digest()
        if found:
            self.kept[key] = {**self.kept.pop(key, {}), **found}
            while len(self.kept) > 10000:
                self.kept.popitem(last=False)
        return self.kept.get(key, {})

    def masked(self, body, free=False):
        """The body with stand-ins, for the record of a call that was refused."""
        return self._walk(body, {}, [False], free)

    def news(self, scope, names):
        """Which findings the audit trail has not been told about, for this session."""
        fresh = [name for name in names if (scope, name) not in self.told]
        for name in fresh:
            self.told[(scope, name)] = True
        while len(self.told) > 10000:
            self.told.popitem(last=False)
        return fresh

    # Tool calls through the gateway.

    def arguments(self, value):
        """The kinds of sensitive data in what an agent is about to send to a tool."""
        if not self.active or self.tool_arguments == "allow":
            return []
        found, denied = {}, [False]
        self._walk(value, found, denied, free=True)
        return sorted({name.rsplit("_", 1)[0][4:].lower() for name in found}) + (["denied_term"] if denied[0] else [])

    def result(self, value):
        """A tool's answer on its way to an agent: the answer to pass on, and what was found in it."""
        if not self.active:
            return value, [], False
        found, kinds, withheld = {}, [], False
        shown = {k: v for k, v in value.items() if k in ("content", "structuredContent", "contents", "messages")}
        new = self._walk(shown, found, [False], free=False)
        if self.tool_results != "allow" and found:
            kinds = sorted({name.rsplit("_", 1)[0][4:].lower() for name in found})
            withheld = self.tool_results == "block"
        if self.injection != "off" and any(_INJECTION.search(normalize(text)) for text in _texts(shown)):
            kinds.append("instructions")
            withheld |= self.injection == "block"
        for kind in kinds:
            self.counts["tool:" + kind] += 1
        if self.mode == "observe" or not kinds:
            return value, kinds, False
        if withheld:
            return value, kinds, True
        if found and self.tool_results == "mask":
            return {**value, **new}, kinds, False
        return value, kinds, False


def _texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, dict)):
        for inner in value.values() if isinstance(value, dict) else value:
            yield from _texts(inner)


class Restorer:
    """Puts the real values back into an answer, whole or as it streams."""

    def __init__(self, found, remember=None):
        self.found, self.remember = found, remember
        self.pattern = re.compile("|".join(map(re.escape, found)))
        self.pending, self.searched, self.whole = bytearray(), 0, None
        self.held, self.count = {}, 0

    def text(self, text, escaped=False):
        def back(match):
            self.count += 1
            value = self.found[match[0]]
            return _escaped(value) if escaped else value
        return self.pattern.sub(back, text)

    def _walk(self, value, skip=None, key=None, free=False):
        """`skip`: texts of a streamed event that were already dealt with, by where they are."""
        if isinstance(value, str):
            return self.text(value, escaped=not free and key in ("arguments", "partial_json"))
        if isinstance(value, list):
            return [self._walk(inner, skip, key, free) for inner in value]
        if isinstance(value, dict):
            if not free and value.get("type") in ("thinking", "redacted_thinking", "thinking_delta", "signature_delta"):
                return value
            own = (skip or {}).get(id(value))
            return {k: v if k == own else self._walk(v, skip, k, free or (k in _FREE and isinstance(v, dict)))
                    for k, v in value.items()}
        return value

    def _note(self, event):
        """A provider that keeps the conversation is told only its ID next time."""
        inner = event.get("response") if isinstance(event.get("response"), dict) else event
        if self.remember and inner.get("object") == "response" and isinstance(inner.get("id"), str):
            self.remember(inner["id"], self.found)
            self.remember = None

    def body(self, data):
        if b"AGL_" not in data and not self.remember:
            return data
        try:
            value = json.loads(data)
            if isinstance(value, dict):
                self._note(value)
            return _dump(self._walk(value)) if b"AGL_" in data else data
        except (ValueError, RecursionError):
            return data

    # A stand-in can be split across any number of streamed pieces, so the end of a piece that could be the
    # start of one waits for the next piece of the same text.

    @staticmethod
    def _slots(event):
        """The growing texts in a streamed event: (which text, where it is, its key, whether it is JSON)."""
        kind = event.get("type")
        if kind == "content_block_delta" and isinstance(event.get("delta"), dict):
            for name in ("text", "partial_json"):
                if isinstance(event["delta"].get(name), str):
                    yield ("block", event.get("index"), name), event["delta"], name, name == "partial_json"
        elif isinstance(kind, str) and kind.endswith(".delta") and not kind.endswith("audio.delta") and isinstance(
                event.get("delta"), str):
            yield ((kind, event.get("item_id"), event.get("output_index"), event.get("content_index")),
                   event, "delta", "arguments" in kind)
        for choice in event.get("choices") or []:
            delta = choice.get("delta") if isinstance(choice, dict) else None
            if isinstance(delta, dict):
                for name in ("content", "reasoning_content", "reasoning"):
                    if isinstance(delta.get(name), str):
                        yield ("choice", choice.get("index"), name), delta, name, False
                for call in delta.get("tool_calls") or []:
                    if isinstance(call, dict) and isinstance((call.get("function") or {}).get("arguments"), str):
                        yield (("call", choice.get("index"), call.get("index")), call["function"], "arguments", True)
            elif isinstance(choice, dict) and isinstance(choice.get("text"), str):
                yield ("text", choice.get("index")), choice, "text", False
        for candidate in event.get("candidates") or []:
            parts = ((candidate.get("content") or {}).get("parts") or []) if isinstance(candidate, dict) else []
            for part in parts[-1:]:
                if isinstance(part, dict) and isinstance(part.get("text"), str) and not part.get("thought"):
                    yield ("candidate", candidate.get("index")), part, "text", False

    @staticmethod
    def _carrier(event, key):
        """An event that holds one growing text of this event and nothing else, for a piece sent on later."""
        outer = {k: v for k, v in event.items() if k not in ("choices", "candidates", "usage", "usageMetadata")}
        if key[0] == "choice":
            outer["choices"] = [{"index": key[1], "delta": {key[2]: ""}, "finish_reason": None}]
        elif key[0] == "call":
            outer["choices"] = [{"index": key[1], "delta": {"tool_calls": [
                {"index": key[2], "function": {"arguments": ""}}]}, "finish_reason": None}]
        elif key[0] == "text":
            outer["choices"] = [{"index": key[1], "text": "", "finish_reason": None}]
        elif key[0] == "candidate":
            outer["candidates"] = [{**({"index": key[1]} if key[1] is not None else {}),
                                    "content": {"role": "model", "parts": [{"text": ""}]}}]
        return copy.deepcopy(outer)

    def _tail(self, text):
        """How much of the end of a text could be the start of a stand-in."""
        longest = 0
        for name in self.found:
            for size in range(min(len(name) - 1, len(text)), longest, -1):
                if text.endswith(name[:size]):
                    longest = size
                    break
        return longest

    @staticmethod
    def _write(head, event):
        return head + b"data: " + _dump(event) + b"\n\n"

    def _release(self, only=None):
        """Send on what was waiting: it turned out not to be a stand-in."""
        out = b""
        for key in [k for k in self.held if only is None or k in only]:
            text, head, event = self.held.pop(key)
            for _, place, name, escaped in self._slots(event):
                place[name] = self.text(text, escaped)
            out += self._write(head, event)
        return out

    def _event(self, raw):
        head, data = b"", []
        for line in raw.splitlines():
            if line.startswith(b"data:"):
                data.append(line[5:].strip())
            elif line and not line.startswith(b":"):
                head += line + b"\n"
        try:
            event = json.loads(b"\n".join(data)) if data else None
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            # A comment keeps the connection open and ends nothing. [DONE] ends everything.
            return (self._release() if data else b"") + raw
        self._note(event)
        slots, out, changed = list(self._slots(event)), b"", False
        if not slots and event.get("type") != "ping":
            out += self._release()
        ended = {("candidate", c.get("index")) for c in event.get("candidates") or []
                 if isinstance(c, dict) and c.get("finishReason")}
        done = [c.get("index") for c in event.get("choices") or [] if isinstance(c, dict) and c.get("finish_reason")]
        # What waited comes before anything this event adds in front of the same text's next piece.
        several = [("candidate", c.get("index")) for c in event.get("candidates") or [] if isinstance(c, dict)
                   and len((c.get("content") or {}).get("parts") or []) > 1]
        out += self._release([k for k in self.held if k in several])
        for key, place, name, escaped in slots:
            text = self.held.pop(key, ("",))[0] + place[name]
            last = key in ended or (key[0] in ("choice", "call", "text") and key[1] in done)
            keep = 0 if last else self._tail(text)
            ready = self.text(text[:len(text) - keep], escaped)
            if keep:
                self.held[key] = (text[len(text) - keep:], head, self._carrier(event, key))
            if ready != place[name]:
                place[name], changed = ready, True
        if done:
            current = {slot[0] for slot in slots}
            out += self._release([k for k in self.held if k[0] in ("choice", "call", "text") and k[1] in done
                                  and k not in current])
        if b"AGL_" in raw:
            # Closing events repeat the whole text. Pieces were already dealt with above.
            event, changed = self._walk(event, {id(place): name for _, place, name, _ in slots}), True
        return out + (self._write(head, event) if changed else raw)

    def feed(self, chunk):
        if self.whole is None and not self.pending and (start := chunk.lstrip()[:1]):
            self.whole = [] if start in (b"[", b"{") else False      # one JSON answer, not an event stream
        if self.whole or self.whole == []:
            self.whole.append(bytes(chunk))
            return b""
        self.pending += chunk
        out, start = [], 0
        while match := _BLANK_LINE.search(self.pending, max(start, self.searched)):
            out.append(self._event(bytes(self.pending[start:match.end()])))
            start = self.searched = match.end()
        del self.pending[:start]
        self.searched = max(0, len(self.pending) - 3)
        return b"".join(out)

    def flush(self):
        if self.whole:
            data, self.whole = b"".join(self.whole), []
            return self.body(data)
        rest, self.pending, self.searched = bytes(self.pending), bytearray(), 0
        return (self._event(rest) if rest else b"") + self._release()
