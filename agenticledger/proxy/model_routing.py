"""Bounded per-route statistics and one-at-a-time canaries shared by replicas."""
import json
import re
import time
from typing import Literal

from fastapi import HTTPException
from pydantic import Field

from .guardrails import Name, Strict, Text
from .pricing import lookup_rates


class Route(Strict):
    teams: list[Name] = Field(min_length=1, max_length=128)
    targets: list[Name] = Field(min_length=1, max_length=4)
    strategy: Literal["ordered", "cost", "latency", "quality"] = "ordered"
    candidate: Name | None = None
    required_text: Text | None = None
    max_latency_ms: int = Field(default=30000, ge=1, le=60000)
    samples: int = Field(default=10, ge=1, le=100)
    every: int = Field(default=10, ge=1, le=1000)
    tools: bool = False


def price(name, incoming, outgoing):
    rates = lookup_rates(name)
    if not rates:
        return None
    return (incoming * rates["input"] + outgoing * rates["output"]) / 1e6


def healthy(state, name):
    return state["metrics"].get(name, {}).get("until", 0) <= time.time()


class Decisions:
    def __init__(self, name, rule, version):
        self.name, self.rule, self.version = name, rule, version
        self.base = rule.targets[0]
        self.candidate = rule.candidate
        # Match whole words/numbers at the edges. "118 days" must not pass "18 days".
        phrase = (rule.required_text or "").strip().casefold()
        self.required = re.compile(
            (r"(?<!\w)" if phrase[:1].isalnum() else "") + re.escape(phrase)
            + (r"(?!\w)" if phrase[-1:].isalnum() else "")
        ) if phrase else None

    def read(self, raw):
        state = json.loads(raw) if raw else {}
        if state.get("version") != self.version:
            state = {"version": self.version, "metrics": {}, "trial": {"status": "idle"}}
        return state

    def recommendation(self, state):
        stats = state["metrics"].get(self.base)
        trial = state["trial"]
        if (not stats or not stats.get("last_passed") or not self.candidate
                or not healthy(state, self.candidate) or not healthy(state, self.base)
                or trial["status"] == "running" or trial.get("pending")
                or (trial["status"] == "rolled back" and not trial.get("recovered"))):
            return None
        usage = stats["passed_in"], stats["passed_out"]
        before, after = price(self.base, *usage), price(self.candidate, *usage)
        if before is None or after is None or before <= after:
            return None
        return (before - after) / stats["passed_samples"] * self.rule.samples

    def change(self, action):
        def update(raw):
            state = self.read(raw)
            trial = state["trial"]
            if action == "start":
                projected = self.recommendation(state)
                if projected is None:
                    raise HTTPException(409, "No eligible trial. Refresh route evidence.")
                state["trial"] = dict(status="running", count=0, seen=0, projected=projected,
                                      savings=0, spend=0, started=time.time(), accounting="delivered")
            elif trial["status"] == "running":
                trial["status"] = "stopped"
            else:
                raise HTTPException(409, "No active trial.")
            return json.dumps(state), state["trial"]
        return update

    def reserve(self, ref, body):
        def update(raw):
            state = self.read(raw)
            trial = state["trial"]
            metrics = state["metrics"]
            eligible = [n for n in self.rule.targets if healthy(state, n)]
            if not eligible:
                raise HTTPException(503, "All targets are cooling down.")
            size = (sum(len(m["content"]) + len(json.dumps(m.get("tool_calls") or "")) for m in body["messages"])
                    + len(json.dumps(body.get("tools") or ""))) / 4

            def rank(name):
                data = metrics.get(name, {})
                if self.rule.strategy == "cost":
                    cost = price(name, size, body["max_tokens"])
                    return cost if cost is not None else float("inf")
                if self.rule.strategy == "quality":
                    return -(data.get("passed", 0) + 1) / (data.get("calls", 0) + 2)
                if self.rule.strategy == "latency":
                    return data.get("latency_ms", 0)
                return 0

            eligible.sort(key=rank)
            if trial.get("pending") and time.time() - trial["dispatched"] > 90:
                trial.pop("pending")
                trial.update(status="rolled back", reason="missing result")
            if (trial["status"] == "running" and not trial.get("pending")
                    and eligible[0] == self.base and healthy(state, self.candidate)):
                trial["seen"] += 1
                if (trial["seen"] - 1) % self.rule.every == 0:
                    trial.update(pending=ref, dispatched=time.time())
                    eligible.insert(0, self.candidate)
            return json.dumps(state), eligible
        return update

    def observe(self, ref, model, value, elapsed, retry, blocked):
        def update(raw):
            state = self.read(raw)
            data = state["metrics"].setdefault(model, dict(calls=0, responses=0, passed=0, incoming=0,
                                                           outgoing=0, spend=0))
            data["calls"] += 1
            data["latency_ms"] = round(0.8 * data.get("latency_ms", elapsed) + 0.2 * elapsed, 2)
            data["until"] = time.time() + 30 if retry else 0
            passed = False
            cost = saving = 0
            if value:
                choice = value["choices"][0]
                text = choice["message"]["content"] or ""
                passed = (not blocked and elapsed <= self.rule.max_latency_ms
                          and choice["finish_reason"] in ("stop", "tool_calls")
                          and (self.required is None or self.required.search(text.casefold()) is not None))
                usage = value["usage"]
                incoming, outgoing = usage["prompt_tokens"], usage["completion_tokens"]
                data["responses"] += 1
                if passed:
                    data["passed_in"] = data.get("passed_in", 0) + incoming
                    data["passed_out"] = data.get("passed_out", 0) + outgoing
                    data["passed_samples"] = data.get("passed_samples", 0) + 1
                data["incoming"] += incoming
                data["outgoing"] += outgoing
                cost = price(model, incoming, outgoing)
                if cost is not None:
                    data["spend"] += cost
                    # Withheld answers still cost money and replace no usable baseline work.
                    saving = (price(self.base, incoming, outgoing) or 0) - cost if passed else -cost
                else:
                    data["unpriced"] = True
            data["passed"] += int(passed)
            data["last_passed"] = passed
            trial = state["trial"]
            if model == self.base and trial["status"] == "rolled back" and passed:
                trial["recovered"] = True
            if trial.get("pending") == ref and model == self.candidate:
                del trial["pending"]
                trial["count"] += 1
                trial["spend"] += cost or 0
                trial["savings"] += saving
                if trial["status"] == "running":
                    if not passed or cost is None:
                        reason = ("provider error" if not value else "output policy" if blocked else
                                  "latency limit" if elapsed > self.rule.max_latency_ms else
                                  "incomplete answer" if choice["finish_reason"] != "stop" else
                                  "missing price" if cost is None else "required phrase missing")
                        trial.update(status="rolled back", reason=reason)
                    elif trial["count"] >= self.rule.samples:
                        trial.update(status="completed")
            return json.dumps(state), passed
        return update
