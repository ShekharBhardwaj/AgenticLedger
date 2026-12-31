"""
Loop & run inference from raw LLM traffic.

The proxy only sees individual LLM calls, but agentic workloads have
structure the calls themselves reveal:

* **ReAct threads** — call N+1 of a tool-use loop contains call N's messages
  plus the assistant reply and tool results. Hashing each message and
  matching known chains as prefixes stitches calls into threads with a
  step index and an explicit prev link, with no client cooperation.

* **Ralph runs** — fresh-context loop iterations (`while :; do claude -p ...`)
  share NO message prefix; each spawn is a new session. They do share a
  system prompt. A new session whose system-prompt hash matches a recently
  seen one is grouped as the next iteration of the same run.

* **Loop health** — a thread issuing the same tool call with the same
  arguments over and over is stuck. Flags are recorded per call, alerts can
  fire, and (opt-in) the proxy can circuit-break the session with a 429
  before more budget burns.

Explicit headers always win over inference: x-agenticledger-run-id and
x-agenticledger-iteration pin run grouping exactly.

Tenant mode checkpoints loop counters and chain hashes. By default,
thread/session state is in-memory and best-effort: a proxy restart forgets
chains (calls then start new threads), and multi-replica deployments need
sticky routing for coherent inference. Run SIGNATURES are the exception:
every change is written through to the store and reloaded at boot, so an
inferred run keeps its identity across restarts — the next iteration joins
the same tile, and a stopped run's wall still matches its loop (#100).
Inference metadata is never a security boundary.
"""

import contextlib
import datetime as _dt
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

# Identity signals come from the canonicalization layer only (#99 contract
# 1): this module never hashes wire bytes itself. The underscore aliases
# keep older call sites and tests working; is_utility_call is re-exported
# for app.py.
from .canonical import count_turns as _count_turns
from .canonical import digest as _digest
from .canonical import is_utility_call  # noqa: F401  (re-export)
from .canonical import message_chain as _message_chain
from .canonical import system_digest as _system_digest

# Consecutive identical tool-call signatures before a thread is flagged stuck.
DEFAULT_REPEAT_THRESHOLD = 3

# Seconds between fresh-context spawns that still count as the same run.
DEFAULT_RUN_GAP_SECONDS = 900.0

_MAX_SESSIONS = 10_000       # LRU bound on tracked sessions
_MAX_THREADS_PER_SESSION = 64

# The flags that trip the circuit breaker (check_block) in block mode.
_BLOCK_FLAGS = frozenset({"repeat_tool_call", "step_budget_exceeded"})


# Claude Code's compaction rewrites history into a summary message with a
# stable opening phrase — the reliable signal that a shrunken, non-matching
# prefix is a continuation rather than a brand-new conversation.
_COMPACTION_MARKER = "this session is being continued"


def _is_compaction_continuation(req) -> bool:
    for m in req.messages[:2]:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(
                b.get("text", "") for b in content
                if isinstance(b, dict) and isinstance(b.get("text"), str)
            )
        if isinstance(content, str) and _COMPACTION_MARKER in content[:400].lower():
            return True
    return False


def _tool_signature(tool_calls: Optional[list]) -> Optional[tuple[str, ...]]:
    if not tool_calls:
        return None
    return tuple(
        f"{_digest(tc.get('name'))}:{_digest(tc.get('arguments'))}"
        for tc in tool_calls
        if isinstance(tc, dict)
    ) or None


@dataclass
class _Thread:
    thread_id: str
    chain: tuple[str, ...]
    step_index: int
    last_action_id: str
    last_tool_sig: Optional[tuple[str, ...]] = None
    repeat_streak: int = 1
    last_ts: float = 0.0
    # Where the step budget counts from. Lifting a loop block re-arms the
    # guard from the current step instead of re-tripping on the next call.
    step_base: int = 0
    # tool_call_id → {tool_name, arguments, issued_by_action_id, issued_ts}
    pending_tools: dict = field(default_factory=dict)


@dataclass
class _SessionState:
    threads: list = field(default_factory=list)
    run_id: Optional[str] = None
    iteration: Optional[int] = None
    flags: set = field(default_factory=set)
    last_seen: float = 0.0


class LoopTracker:
    """Stateful inference over the capture stream. One instance per app.

    Not thread-safe by design: the proxy calls annotate() from a single event
    loop (sync capture) or a single FIFO worker (async capture), never
    concurrently.
    """

    def __init__(
        self,
        repeat_threshold: int = DEFAULT_REPEAT_THRESHOLD,
        run_gap_seconds: float = DEFAULT_RUN_GAP_SECONDS,
        max_steps: Optional[int] = None,
        completion_promise: Optional[str] = None,
        clock=time.time,
    ) -> None:
        self._repeat_threshold = repeat_threshold
        self._run_gap = run_gap_seconds
        self._max_steps = max_steps
        self._promise_re = None
        if completion_promise:
            # An invalid pattern leaves promise detection off.
            with contextlib.suppress(re.error):
                self._promise_re = re.compile(completion_promise)
        self._clock = clock
        self._sessions: dict[str, _SessionState] = {}
        # (app-or-framework, system-prompt hash) → run grouping state
        self._run_sigs: dict[tuple, dict] = {}
        # Write-through hook: called with (key, sig) on every signature
        # claim/refresh/advance so the store can mirror it. Wired by app
        # startup; None in bare unit tests.
        self._on_sig_change = None

    def checkpoint(self, session_id):
        """Only guard state and digests. Never persist prompts, pending tool payloads or tool names."""
        state = self._sessions.get(session_id or "-")
        if not state:
            return None
        threads = []
        for thread in state.threads:
            threads.append(dict(thread_id=thread.thread_id, chain=thread.chain, step_index=thread.step_index,
                                last_action_id=thread.last_action_id, repeat_streak=thread.repeat_streak,
                                last_ts=thread.last_ts, step_base=thread.step_base,
                                last_tool_sig=thread.last_tool_sig))
        return json.dumps(dict(threads=threads, flags=sorted(state.flags), run_id=state.run_id,
                               iteration=state.iteration, last_seen=state.last_seen))

    async def recover(self, store):
        for row in await store.load_checkpoints(_MAX_SESSIONS):
            self.restore(row["session_id"], row["payload"])

    def restore(self, session_id, payload):
        data = json.loads(payload)
        threads = []
        for row in data.pop("threads"):
            row["chain"] = tuple(row["chain"])
            if row["last_tool_sig"]:
                row["last_tool_sig"] = tuple(row["last_tool_sig"])
            threads.append(_Thread(**row))
        self._sessions[session_id] = _SessionState(threads=threads, flags=set(data.pop("flags")), **data)

    def set_persistence(self, on_sig_change) -> None:
        self._on_sig_change = on_sig_change

    def load_signatures(self, rows: list) -> None:
        """Seed the signature table from the store at boot. Boot-time only:
        rows never overwrite live in-memory state."""
        for row in rows:
            key = (row["app_key"], row["digest"])
            if key not in self._run_sigs:
                self._run_sigs[key] = {
                    "run_id": row["run_id"],
                    "iteration": _as_int(row["iteration"]),
                    "last_seen": float(row["last_seen"]),
                }

    def _sig_changed(self, key: tuple, sig: dict) -> None:
        if self._on_sig_change is not None:
            with contextlib.suppress(Exception):
                self._on_sig_change(key, sig)

    # ── enforcement-time resolution (the kill switch's eyes) ─────────────────

    def resolve_run(self, req, meta: dict) -> Optional[str]:
        """Which run would this incoming call belong to? Read-only; the
        same lookup capture uses before it commits. Returns None when the
        tracker cannot know — enforcement then has nothing to match, which
        fails open by design."""
        try:
            return self.lookup(req, meta)[0]
        except Exception:
            return None

    def lookup(self, req, meta: dict) -> tuple[Optional[str], Optional[int], str]:
        """THE run question, answered once: explicit attribution wins; a
        session the tracker has seen keeps its run; a fresh-context call
        resolves through the live signature table. Returns (run_id,
        iteration, source) with source in explicit | inferred | none.
        Read-only: commit paths call this and then write."""
        explicit = meta.get("run_id")
        if explicit:
            return explicit, _as_int(meta.get("iteration")), "explicit"
        state = self._sessions.get(meta.get("session_id") or "-")
        if state is not None and state.run_id:
            return state.run_id, state.iteration, "inferred"
        key = self._signature_key(req, meta)
        sig = self._live_signature(key, self._clock()) if key else None
        if sig is not None:
            return sig["run_id"], sig["iteration"], "inferred"
        return None, None, "none"

    def _signature_key(self, req, meta: dict) -> Optional[tuple]:
        """(app-or-framework, stable system digest): the one key every run
        grouping decision uses."""
        digest = _system_digest(req)
        if digest is None:
            return None
        source = meta.get("app_id") or meta.get("framework") or "-"
        if meta.get("person_id"):       # two people with the same tool are not one loop
            source += " person:" + meta["person_id"]
        return (source, digest)

    def _live_signature(self, key: tuple, now: float) -> Optional[dict]:
        """The signature's run, if its loop knocked within the run gap."""
        sig = self._run_sigs.get(key)
        if sig is not None and now - sig["last_seen"] <= self._run_gap:
            return sig
        return None

    # ── capture-time annotation ──────────────────────────────────────────────

    def annotate(self, action_id: str, req, resp, meta: dict) -> dict:
        """Infer loop fields for one captured call. Returns the columns to
        store: thread_id, step_index, turn_index, prev_action_id, run_id,
        iteration, loop_flags. Never raises."""
        try:
            return self._annotate(action_id, req, resp, meta)
        except Exception:
            return {
                "thread_id": None, "step_index": None, "turn_index": None,
                "prev_action_id": None,
                "run_id": meta.get("run_id"), "iteration": _as_int(meta.get("iteration")),
                "loop_flags": None,
                "tool_executions": [],
            }

    def _annotate(self, action_id: str, req, resp, meta: dict) -> dict:
        now = self._clock()
        session_id = meta.get("session_id") or "-"
        state = self._session(session_id)
        state.last_seen = now

        # ── Run grouping (explicit headers win; else fresh-context inference)
        run_id = meta.get("run_id")
        iteration = _as_int(meta.get("iteration"))
        if run_id is None:
            # Shallow-context calls may group; deep conversations never do.
            # Retrying on later calls (not just the session's first) heals
            # sessions whose opening call carried no usable signature.
            if state.run_id is None and _count_turns(req.messages) <= 2:
                self._assign_run(state, req, meta, now)
            run_id = state.run_id
            if iteration is None:
                iteration = state.iteration
        else:
            state.run_id, state.iteration = run_id, iteration

        # Signature bridging: one agent invocation fires more than one call
        # shape (Claude Code: the main call plus a context companion), and
        # which lands first is a race. Registering EVERY digest a session
        # exhibits against its inferred run means the next iteration joins
        # the same run no matter which call of its pair arrives first.
        if run_id and run_id.startswith("auto-run-"):
            self._register_sig(req, meta, run_id, state.iteration or 1, now)

        # ── Thread stitching via message-chain prefix match
        chain = _message_chain(req.messages)
        thread = self._match_thread(state, chain)
        new_flags: list[str] = []

        # Compaction tolerance: a rewritten history breaks the prefix chain,
        # but Claude Code's continuation marker identifies it — re-link to the
        # session's most recently active thread instead of minting a phantom
        # new one, and record the event so the rewrite is visible.
        if thread is None and state.threads and _is_compaction_continuation(req):
            thread = max(state.threads, key=lambda t: t.last_ts)
            new_flags.append("context_compaction")

        if thread is None:
            thread = _Thread(
                thread_id=f"t-{action_id[:13]}", chain=chain,
                step_index=1, last_action_id=action_id,
            )
            state.threads.append(thread)
            del state.threads[:-_MAX_THREADS_PER_SESSION]
            prev_action_id = None
        else:
            prev_action_id = thread.last_action_id
            thread.step_index += 1
            thread.chain = chain
            thread.last_action_id = action_id
        thread.last_ts = now

        # ── Stuck-loop detection: identical tool-call signature streaks
        sig = _tool_signature(resp.tool_calls)
        if sig is not None and sig == thread.last_tool_sig:
            thread.repeat_streak += 1
            if thread.repeat_streak >= self._repeat_threshold:
                new_flags.append("repeat_tool_call")
        else:
            thread.repeat_streak = 1
        thread.last_tool_sig = sig

        if (self._max_steps is not None
                and thread.step_index - thread.step_base >= self._max_steps):
            new_flags.append("step_budget_exceeded")

        # Completion promise: a runner-visible "the loop is done" signal in the
        # response text (e.g. an exact COMPLETE marker). Recorded as a flag so
        # run status survives proxy restarts via the loop_flags column.
        if (
            self._promise_re is not None
            and resp.content
            and self._promise_re.search(resp.content)
        ):
            new_flags.append("completion_promise")

        state.flags.update(new_flags)

        # ── Tool-execution pairing: results in THIS request resolve tool
        # calls issued by the thread's previous response. The proxy never sees
        # the tool run — the gap between the two calls IS its wall-clock time.
        executions = self._pair_tools(thread, action_id, session_id, req, resp)

        return {
            "thread_id": thread.thread_id,
            "step_index": thread.step_index,
            "turn_index": _count_turns(req.messages),
            "prev_action_id": prev_action_id,
            "run_id": run_id,
            "iteration": iteration,
            "loop_flags": json.dumps(new_flags) if new_flags else None,
            "tool_executions": executions,
        }

    def _pair_tools(self, thread: _Thread, action_id: str, session_id: str,
                    req, resp) -> list[dict]:
        executions: list[dict] = []
        for tr in req.tool_results or []:
            call_id = tr.get("tool_call_id") or tr.get("tool_use_id")
            if not isinstance(call_id, str):
                continue   # a malformed id must not cost the call its place in the thread
            pending = thread.pending_tools.pop(call_id, None)
            if pending is None:
                continue
            executions.append({
                "tool_call_id": call_id,
                "tool_name": pending["tool_name"],
                "arguments": pending["arguments"],
                "issued_by_action_id": pending["issued_by_action_id"],
                "resolved_by_action_id": action_id,
                "session_id": session_id,
                "thread_id": thread.thread_id,
                "latency_ms": max(round((req.timestamp - pending["issued_ts"]) * 1000), 0),
                "is_error": bool(tr.get("is_error")) if tr.get("is_error") is not None else None,
                "timestamp": req.timestamp,
            })
        # Register this response's tool calls as pending for the next call.
        issued_ts = req.timestamp + (resp.latency_ms or 0) / 1000
        for tc in resp.tool_calls or []:
            if isinstance(tc, dict) and tc.get("id"):
                thread.pending_tools[tc["id"]] = {
                    "tool_name": tc.get("name"),
                    "arguments": tc.get("arguments"),
                    "issued_by_action_id": action_id,
                    "issued_ts": issued_ts,
                }
        # Bound memory: abandoned tool calls (never resolved) are dropped
        # beyond a small cap rather than accumulating forever.
        if len(thread.pending_tools) > 32:
            for key in list(thread.pending_tools)[:-32]:
                del thread.pending_tools[key]
        return executions

    # ── request-time circuit breaker ─────────────────────────────────────────

    def check_block(self, session_id: Optional[str]) -> Optional[str]:
        """Return a block reason when the session tripped a loop guard.
        Cheap dict lookups only — safe on the hot path."""
        state = self._sessions.get(session_id or "-")
        if state is None:
            return None
        if "repeat_tool_call" in state.flags:
            return (
                f"Loop guard: the agent issued the same tool call with identical "
                f"arguments {self._repeat_threshold}+ times in a row. Session: {session_id}"
            )
        if "step_budget_exceeded" in state.flags:
            return (
                f"Loop guard: a thread in this session exceeded the "
                f"{self._max_steps}-step budget. Session: {session_id}"
            )
        return None

    def lift_block(self, session_id: Optional[str]) -> bool:
        """Lift a loop block without a restart. The guards re-arm from
        now: every thread gets a fresh step budget and its repeat streak
        starts over, so the next call flows and the same loop trips the
        wall again only by repeating itself again. Returns whether a
        block was in place. Never raises."""
        state = self._sessions.get(session_id or "-")
        if state is None:
            return False
        was_blocked = bool(state.flags & _BLOCK_FLAGS)
        state.flags -= _BLOCK_FLAGS
        for thread in state.threads:
            thread.repeat_streak = 1
            thread.step_base = thread.step_index
        return was_blocked

    # ── internals ────────────────────────────────────────────────────────────

    def _session(self, session_id: str) -> _SessionState:
        state = self._sessions.get(session_id)
        if state is None:
            if len(self._sessions) >= _MAX_SESSIONS:
                oldest = min(self._sessions, key=lambda k: self._sessions[k].last_seen)
                del self._sessions[oldest]
            state = _SessionState()
            self._sessions[session_id] = state
        return state

    def observe_blocked(self, req, meta: dict, run_id: str) -> Optional[int]:
        """A refusal happened at the wall for `run_id`. Record enough state
        that the session's follow-up calls (client retries, companion calls)
        resolve to the same walled run, and keep the run's signature alive
        while its loop keeps knocking: a stop must never launder a loop into
        a fresh identity. Returns the iteration number the refusal should
        file under — a NEW session knocking at the wall is the loop
        attempting its next iteration, so it gets the next number and the
        amber lands after the blue, not in a "?" bucket. Never raises."""
        try:
            now = self._clock()
            state = self._session(meta.get("session_id") or "-")
            state.last_seen = now
            if state.run_id is None:
                state.run_id = run_id
                key = self._signature_key(req, meta)
                sig = self._live_signature(key, now) if key else None
                if sig is not None and sig["run_id"] == run_id:
                    sig["iteration"] = (sig["iteration"] or 0) + 1
                    sig["last_seen"] = now
                    self._sig_changed(key, sig)
                    state.iteration = sig["iteration"]
            self._register_sig(req, meta, run_id, state.iteration or 1, now)
            return state.iteration
        except Exception:
            return None

    def _register_sig(self, req, meta: dict, run_id: str, iteration: int, now: float) -> None:
        """Point a signature at a run: claim it if free or expired, refresh
        it if already ours. A live signature owned by a DIFFERENT run is
        never stolen — that is what keeps simultaneous loops separate."""
        key = self._signature_key(req, meta)
        if key is None:
            return
        sig = self._live_signature(key, now)
        if sig is None:
            sig = {"run_id": run_id, "iteration": iteration, "last_seen": now}
            self._run_sigs[key] = sig
            self._sig_changed(key, sig)
        elif sig["run_id"] == run_id:
            sig["last_seen"] = now
            self._sig_changed(key, sig)

    def _assign_run(self, state: _SessionState, req, meta: dict, now: float) -> None:
        """Group fresh-context sessions sharing a system prompt into a run:
        join the live signature's run, or mint a new one."""
        key = self._signature_key(req, meta)
        if key is None:
            return
        sig = self._live_signature(key, now)
        if sig is not None:
            sig["iteration"] = (sig["iteration"] or 0) + 1
            sig["last_seen"] = now
        else:
            # The auto- prefix marks inferred runs so read paths can hide
            # one-iteration "runs" (every one-off session starts one) until a
            # second fresh-context iteration confirms an actual loop.
            sig = {"run_id": f"auto-run-{uuid.uuid4().hex[:12]}", "iteration": 1, "last_seen": now}
            self._run_sigs[key] = sig
        self._sig_changed(key, sig)
        state.run_id = sig["run_id"]
        state.iteration = sig["iteration"]

    @staticmethod
    def _match_thread(state: _SessionState, chain: tuple[str, ...]) -> Optional[_Thread]:
        best: Optional[_Thread] = None
        for t in state.threads:
            if (
                len(t.chain) <= len(chain)
                and chain[: len(t.chain)] == t.chain
                and (best is None or len(t.chain) > len(best.chain))
            ):
                best = t
        return best


def _as_int(value) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def end_marker_holds(run: dict, ended_at: Optional[float]) -> bool:
    """The runner's "loop exited" marker holds only until the run speaks
    again: calls newer than the marker mean the loop came back (a rerun of
    the same name, an always-on agent), and the run is live again until
    the runner ends it anew or the silence window closes. Without this, a
    run that ended once read ended FOREVER, mid-stream included."""
    if ended_at is None:
        return False
    with contextlib.suppress(Exception):
        last = _dt.datetime.fromisoformat(str(run.get("last_call_at")))
        return last.timestamp() <= float(ended_at)
    return True


def with_run_status(run: dict, run_gap_seconds: float = DEFAULT_RUN_GAP_SECONDS,
                     explicitly_ended: bool = False, stopped: bool = False) -> dict:
    """Derive a runner-facing status from the aggregate row.

    Precedence: operator stop (the kill switch outranks everything: the
    human said stop) → completion promise → an explicit end marker (the
    runner told us the loop exited) → inactivity inference (last call
    older than the run-gap window) → flags → running. Flags describe a
    LIVE run in trouble; a run that went silent days ago is ended, flags
    or not — a 3-day-dead flagged run reading "live" was found on the
    user's own board."""
    promise_seen = bool(run.pop("promise_seen", 0))
    if stopped:
        run["status"] = "stopped"
    elif promise_seen:
        run["status"] = "complete"
    elif explicitly_ended:
        run["status"] = "ended"
    else:
        run["status"] = "flagged" if run.get("flagged_calls") else "running"
        last = run.get("last_call_at")
        with contextlib.suppress(Exception):
            last_dt = _dt.datetime.fromisoformat(str(last))
            age = (_dt.datetime.now(_dt.timezone.utc) - last_dt).total_seconds()
            if age > run_gap_seconds:
                run["status"] = "ended"
    return run
