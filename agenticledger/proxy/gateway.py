"""Explicit same-upstream model pools. One smooth weighted rotation per rule and worker."""
import json
import re
from collections import Counter
from dataclasses import dataclass

import httpx2 as httpx

from .gateway_cache import SemanticCache

_PATHS = {"v1/chat/completions": "openai", "v1/responses": "openai", "v1/messages": "anthropic"}
_RETRY = {429, 502, 503, 504, 529}
_MODEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./:@+-]{0,255}")


def _model(name):
    return isinstance(name, str) and _MODEL.fullmatch(name)


def _validate(rule):
    fields = {"provider", "model", "targets", "fallbacks", "max_bytes", "tools", "semantic_cache"}
    if (not isinstance(rule, dict) or rule.keys() - fields
            or rule.get("provider") not in ("openai", "anthropic") or not _model(rule.get("model"))):
        raise ValueError("Expected a gateway rule with provider, model and known fields.")
    targets = rule.get("targets")
    if (not isinstance(targets, dict) or not 1 <= len(targets) <= 16
            or any(not _model(m) or type(w) is not int or not 1 <= w <= 10000 for m, w in targets.items())):
        raise ValueError("Gateway targets need 1–16 model names with integer weights from 1 to 10000.")
    fallbacks = rule.get("fallbacks", [])
    if (not isinstance(fallbacks, list) or len(fallbacks) > 3 or not all(map(_model, fallbacks))
            or len(set(fallbacks)) != len(fallbacks) or set(fallbacks).intersection(targets)):
        raise ValueError("Use up to three distinct fallback models outside the primary pool.")
    if "max_bytes" in rule and (type(rule["max_bytes"]) is not int or rule["max_bytes"] <= 0):
        raise ValueError("Gateway max_bytes must be a positive integer.")
    if any(key in rule and type(rule[key]) is not bool for key in ("tools", "semantic_cache")):
        raise ValueError("Gateway tools and semantic_cache must be booleans.")
    if rule.get("semantic_cache") and (rule["provider"] != "openai" or rule.get("tools")):
        raise ValueError("Semantic caching requires an OpenAI chat rule without required tools.")


class Pool:
    def __init__(self, rule):
        _validate(rule)
        self.rule = rule
        self.credit = dict.fromkeys(rule["targets"], 0)
        self.attempts = Counter()
        self.stats = Counter()
        self.active = True

    def matches(self, provider, model, size, tools):
        r = self.rule
        return (r["provider"] == provider and r["model"] == model
                and r.get("tools", tools) == tools and size <= r.get("max_bytes", size))

    def select(self):
        weights = self.rule["targets"]
        for name, weight in weights.items():
            self.credit[name] += weight
        primary = max(self.credit, key=self.credit.get)
        self.credit[primary] -= sum(weights.values())
        return [primary, *self.rule.get("fallbacks", [])]


@dataclass
class Plan:
    pool: Pool
    models: list[str]
    attempts: int = 0
    cache: str = "bypass"

    @property
    def model(self):
        return self.models[max(0, self.attempts - 1)]

    def headers(self):
        return {"x-agenticledger-model": self.model,
                "x-agenticledger-attempts": str(self.attempts),
                "x-agenticledger-cache": self.cache}

    async def send(self, client, url, body, headers, query, stopped, *, stream=False):
        """Only change the model. Never replay a partial stream or ambiguous read/write error."""
        for index, model in enumerate(self.models):
            body["model"] = model
            self.attempts += 1
            self.pool.attempts[model] += 1
            if index:
                self.pool.stats["fallbacks"] += 1
            more = index + 1 < len(self.models)
            args = dict(content=json.dumps(body, separators=(",", ":")).encode(), headers=headers, params=query)
            context = None
            try:
                if stream:
                    context = client.stream("POST", url, **args)
                    response = await context.__aenter__()
                else:
                    response = await client.request("POST", url, **args)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if more and not stopped():
                    continue
                raise
            if not more or response.status_code not in _RETRY or stopped():
                return response, context
            if context:
                await context.__aexit__(None, None, None)
            # Closing the rejected stream can yield to an operator stop.
            if stopped():
                raise httpx.ConnectError("Gateway fallback stopped by operator.")


class Gateway:
    def __init__(self, config, *, allow_cache):
        if isinstance(config, str):
            config = json.loads(config)
        if config is None:
            config = {}
        if not isinstance(config, dict) or config.keys() - {"routes", "cache"}:
            raise ValueError("Gateway configuration accepts routes and cache only.")
        routes = config.get("routes", [])
        self.retired = Counter()
        self.pools = self.compile(routes, cache_configured="cache" in config)
        self.cache = SemanticCache(config["cache"]) if "cache" in config else None
        self.allow_cache = allow_cache

    @staticmethod
    def compile(routes, *, cache_configured):
        if not isinstance(routes, list) or len(routes) > 128:
            raise ValueError("Gateway routes must be a list of at most 128 rules.")
        pools = []
        for index, rule in enumerate(routes, 1):
            try:
                pool = Pool(rule)
                if rule.get("semantic_cache") and not cache_configured:
                    raise ValueError("Configure a local gateway cache before enabling semantic_cache.")
            except ValueError as exc:
                raise ValueError(f"Rule {index}. {exc}") from exc
            pools.append(pool)
        return pools

    def activate(self, pools):
        # Plans already dispatched retain their original pool and fallback order.
        for pool in self.pools:
            self.retired.update(pool.stats)
            # In-flight requests may still record attempts after publication.
            pool.stats = self.retired
            pool.active = False
        self.clear()
        self.pools = pools

    def plan(self, path, body, size):
        if path not in _PATHS or not body:
            return None
        tools = bool(body.get("tools") or body.get("functions"))
        for pool in self.pools:
            if pool.matches(_PATHS[path], body.get("model"), size, tools):
                return Plan(pool, pool.select())
        return None

    def clear(self):
        if self.cache:
            self.cache.clear()

    def report(self):
        return {"routes": [dict(rule=p.rule, attempts=dict(p.attempts), stats=dict(p.stats))
                           for p in self.pools],
                "cache_enabled": bool(self.cache and self.allow_cache),
                "entries": len(self.cache.entries) if self.cache else 0}

    def metrics(self):
        for field in ("requests", "fallbacks", "hits", "misses", "embedding_errors"):
            name = f"agenticledger_gateway_{field}_total"
            yield f"# TYPE {name} counter"
            yield f"{name} {self.retired[field] + sum(p.stats[field] for p in self.pools)}"
