"""Bulk replay planning and dispatch for immutable evaluation dataset versions."""
import asyncio
import logging
import secrets
import time
from collections import Counter

from fastapi import HTTPException

from .replay import (
    CANCELLED_BATCH,
    STOPPED_REPLAY,
    NotTranslatable,
    build_cross_request,
    replayable_reason,
)
from .reports import estimate_whatif

logger = logging.getLogger(__name__)


class Reviews:
    """Short-lived, single-use cost confirmations. Never retain request or response text."""

    def __init__(self):
        self.pending = {}

    def issue(self, key):
        now = time.monotonic()
        while self.pending:
            first = next(iter(self.pending))
            if len(self.pending) < 256 and self.pending[first][0] > now:
                break
            del self.pending[first]
        token = secrets.token_urlsafe(32)
        self.pending[token] = (now + 600, key)
        return token

    def consume(self, token, key):
        if isinstance(token, str):
            expires, saved = self.pending.get(token, (0, None))
            if expires > time.monotonic() and saved == key:
                del self.pending[token]
                return
        raise HTTPException(409, "Review this dataset version, destination and cost again before replaying.")


async def plan_dataset(store, data, model, provider, resolve, targets, same_provider):
    """Plan from filing and token metadata. Load full requests only for translation checks."""
    skipped = Counter()
    ids = []
    for case in data["cases"]:
        if not case.get("action_id"):
            skipped["Standalone question without a recorded request"] += 1
        elif not case.get("verified_by"):
            skipped["Awaiting review"] += 1
        else:
            ids.append(case["action_id"])
    rows = {row["action_id"]: row for row in await store.dataset_inputs(ids)}
    steps = [rows[key] for key in ids if key in rows]
    blocked = target = estimate = None
    missing = data["original_count"] - len(data["cases"]) + len(ids) - len(steps)
    if missing:
        skipped["Expired source"] += missing
        blocked = "Source calls expired. Save a new dataset version before replaying."
    elif not steps:
        blocked = "Verify at least one case linked to a captured call to start a replay."
    elif any(row["framework"] == "replay" or replayable_reason(row) for row in steps):
        blocked = "A verified call is no longer replayable. Review the dataset first."
    elif model:
        target = resolve(steps[0], model, provider)
        cross = [r for r in steps if r["provider"] != target]
        if target not in targets and (not same_provider or cross):
            blocked = "This destination is unavailable for the selected cases. Choose another provider."
        else:
            for row in cross:
                original = await store.get(row["action_id"])
                if not original:
                    blocked = "A source call was removed. Review the dataset first."
                    break
                try:
                    build_cross_request(original, model, target)
                except NotTranslatable:
                    blocked = "Some inputs cannot be converted for this destination. Choose another provider."
                    break
            price = estimate_whatif(steps, model, target)
            if price and price["calls"] == len(steps):
                estimate = price["estimated_cost_usd"]
    info = dict(eligible=len(steps), total=data["original_count"], skipped=dict(skipped),
                provider=target, estimated_cost_usd=estimate, blocked=blocked,
                dataset_id=data["dataset_id"], version=data["version"], selection=None)
    return steps, info


def review_key(principal, info, model, steps, generation):
    return (principal.source, principal.person_id, principal.token_id, info["dataset_id"], info["version"],
            model, info["provider"], info["estimated_cost_usd"], generation,
            tuple(row["action_id"] for row in steps))


async def run_dataset(state, job, steps, generation, load, send):
    """Serial within a job, bounded across jobs. Do not automatically retry billable work."""
    for i, source in enumerate(steps):
        action_id = source["action_id"]
        status = "cancelled_batch"
        result_id = None
        try:
            if state.calls_stopped or generation != state.stop_generation:
                status = "cancelled"
            elif not job["cancel_requested"]:
                async with state.dataset_slots:
                    if not job["cancel_requested"]:
                        original = await load(action_id)
                        if not original:
                            job["cancel_requested"] = True
                        elif not job["cancel_requested"]:
                            result = await send(original)
                            status, result_id = "ok", result["action_id"]
        except asyncio.CancelledError:
            raise
        except Exception:
            # Provider errors and request bodies never go into a retained job.
            status = "failed"
        if state.calls_stopped or generation != state.stop_generation:
            if not result_id:
                status = "cancelled"
        elif job["cancel_requested"] and not result_id:
            status = "cancelled_batch"
        try:
            await state.store.record_replay(
                job["job_id"], i, {"status": status, "replay_action_id": result_id})
        except Exception:
            logger.exception("Could not record dataset replay %s", job["job_id"])
            job["cancel_requested"] = True
        job["done"] += 1
        job["steps"].append({
            "original_action_id": action_id,
            "status": "cancelled" if status == "cancelled_batch" else status,
            "reason": {"cancelled_batch": CANCELLED_BATCH, "cancelled": STOPPED_REPLAY}.get(status),
        })
