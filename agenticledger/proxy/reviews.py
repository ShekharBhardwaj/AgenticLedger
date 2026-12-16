"""User-initiated review of retained dataset answers. No automated grading side effects."""
import json
import time
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import semantic
from .auth import ROLE_EDITOR, ROLE_VIEWER, role_satisfies
from .comparisons import valid_text
from .datasets import dataset_payload
from .evaluation import complete_response
from .redact import CAPTURE_FULL

_PATH = "/api/replay/jobs/{job_id}/reviews"


def _response(data):
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def install_reviews(app, require, audit, read_replay, targets, policy, redactor, capture_level):
    async def load(request, job_id, action_id):
        if not valid_text(action_id) or not action_id or job_id.startswith("db:"):
            raise HTTPException(400, "Choose a dataset replay step.")
        job = await read_replay(job_id, request, progress_only=True)
        if job["scope"] != "dataset" or job["status"] == "running":
            raise HTTPException(409, "Choose a finished dataset replay.")
        item = await request.app.state.store.review_input(job_id, action_id)
        if not item:
            raise HTTPException(404, "This reviewed case is no longer available.")
        if not complete_response(item) or not (item.get("content") or "").strip():
            raise HTTPException(409, "Choose a complete text response.")
        data = semantic.evidence(json.loads(item["document"]), item["content"], redactor)
        return item, data

    @app.get(_PATH)
    async def review_details(request: Request, job_id: str, action_id: str):
        principal = await require(request, ROLE_VIEWER)
        item, data = await load(request, job_id, action_id)
        await audit(principal, request, "answer_review_read", job_id)
        history = await request.app.state.store.review_history(job_id)
        paid = [r.get("cost_usd") for r in history if r["method"] != "human"]
        return _response(dict(data, case=item["position_in_set"] + 1,
                              can_edit=role_satisfies(principal.role, ROLE_EDITOR) and capture_level == CAPTURE_FULL,
                              targets=[{"provider": p, "host": semantic.destination(v["url"]),
                                        "models": v.get("review_models", {})}
                                       for p, v in targets.items() if p in ("openai", "anthropic")],
                              reviews=[r for r in history if r["action_id"] == action_id],
                              agreement=semantic.agreement(history), requests=len(paid),
                              cost_usd=round(sum(n for n in paid if n is not None), 8),
                              unpriced=paid.count(None)))

    @app.post(_PATH + "/{operation}")
    async def review_answer(request: Request, job_id: str, operation: str):
        principal = await require(request, ROLE_EDITOR)
        if capture_level != CAPTURE_FULL:
            raise HTTPException(403, "Reviewing answers requires full capture.")
        state = request.app.state
        generation = state.stop_generation
        payload = await dataset_payload(request)
        action_id = payload.get("action_id")
        actor = principal.name or principal.person_id or principal.token_id or principal.source
        if operation == "human":
            if set(payload) != {"action_id", "verdict"} or payload["verdict"] not in ("pass", "fail"):
                raise HTTPException(400, "Choose pass or fail.")
            item, _ = await load(request, job_id, action_id)
            result = dict(method="human", verdict=payload["verdict"])
            await audit(principal, request, "answer_review_human", job_id)
        elif operation in ("preview", "run"):
            async with state.dataset_slots:
                item, data = await load(request, job_id, action_id)
                preview, path, body, digest = semantic.prepare(payload, data, targets, policy)
                key = ("answer-review", principal.source, principal.person_id, principal.token_id,
                       job_id, action_id, item["replay_action_id"], generation, path, digest,
                       preview["provider"], preview["host"], preview["estimated_cost_usd"])
                if state.calls_stopped or generation != state.stop_generation:
                    raise HTTPException(409, "Calls are stopped. Review the cost again after resuming.")
                if operation == "preview":
                    return _response(dict(preview, selection=state.dataset_reviews.issue(key)))
                state.dataset_reviews.consume(payload.get("selection"), key)
                provider = preview["provider"]
                await audit(principal, request, "answer_review_dispatch", job_id,
                            f"method={preview['method']} provider={provider} model={preview['model']}")
                # Auditing can yield to retention, erasure or changes to project visibility.
                current, _ = await load(request, job_id, action_id)
                if current != item or state.calls_stopped or generation != state.stop_generation:
                    raise HTTPException(409, "The review context changed or calls stopped.")
                outcome = await semantic.execute(state.replay_clients[provider], targets[provider]["key"],
                                                 preview, path, body)
                result = dict(preview, **outcome)
        else:
            raise HTTPException(404, "Unknown review action.")
        result["reviewed_by"] = actor
        saved = await state.store.save_review(str(uuid.uuid4()), time.time(), json.dumps(result, allow_nan=False),
                                              job_id, item["position_in_job"], item["replay_action_id"])
        if not saved:
            raise HTTPException(409, "Review source removed. Any dispatched request may still incur charges.")
        return _response(result)
