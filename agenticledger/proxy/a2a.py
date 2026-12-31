"""A2A v0.3 JSON-RPC text handoffs, including sender-scoped delivery tasks."""
import re
import time
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .agents import _body
from .inbox import write
from .mcp import _err, _ok

_PRIVATE = {"Cache-Control": "no-store"}
_KEY = re.compile(r"[A-Za-z0-9._-]{1,128}")


def message(text, ref, role):
    return dict(kind="message", messageId=ref, role=role, parts=[dict(kind="text", text=text)])


def task(ref, state):
    return dict(kind="task", id=ref, contextId=ref, status=dict(state=state))


def install(app, gateway, identify, audit, deliver):
    async def sender(request, recipient):
        actor = await identify(request)
        if not gateway.a2a_url:
            raise HTTPException(404, "This ledger has no agent-to-agent address. Set a2a_url.")
        if not gateway.decide(actor, "handoff", None, recipient)[0].allowed:
            await audit(actor, request, "a2a_denied", actor.ref())
            raise HTTPException(403, "No access to that recipient.")
        return actor

    @app.get("/agents/a2a/{recipient}/.well-known/agent-card.json")
    async def discover(request: Request, recipient: str):
        await sender(request, recipient)
        return JSONResponse(dict(protocolVersion="0.3.0", preferredTransport="JSONRPC",
            name=recipient, description="Governed delivery of text to " + recipient,
            url=gateway.a2a_url + "/agents/a2a/" + recipient, version="1.0.0",
            capabilities=dict(streaming=False, pushNotifications=False),
            securitySchemes={"agent": dict(type="http", scheme="bearer")}, security=[{"agent": []}],
            defaultInputModes=["text/plain"], defaultOutputModes=["text/plain"],
            skills=[dict(id="handoff", name="Handoff", description="Deliver a text message", tags=["delivery"])]),
            headers=_PRIVATE)

    @app.post("/agents/a2a/{recipient}")
    async def rpc(request: Request, recipient: str):
        actor = await sender(request, recipient)
        body = await _body(request)
        ref, method, params = body.get("id"), body.get("method"), body.get("params", {})
        if (body.get("jsonrpc") != "2.0" or type(ref) not in (int, str) or not isinstance(method, str)
                or not isinstance(params, dict)):
            return JSONResponse(_err(None, -32600, "Invalid JSON-RPC request."), status_code=400)

        def error(code, reason):
            return JSONResponse(_err(ref, code, reason), headers=_PRIVATE)

        if method == "message/send":
            msg = params.get("message")
            config = params.get("configuration", {})
            if (not isinstance(config, dict) or config.keys() - {"blocking", "acceptedOutputModes", "historyLength"}
                    or config.get("blocking") is True and recipient in gateway.queued
                    or not isinstance(msg, dict) or msg.get("kind") != "message" or msg.get("role") != "user"
                    or not isinstance(msg.get("messageId"), str) or not _KEY.fullmatch(msg["messageId"])
                    or msg.keys() - {"kind", "role", "parts", "messageId"}
                    or not isinstance(msg.get("parts"), list) or len(msg["parts"]) != 1):
                return error(-32602, "Send a new user message with an ID and one text part.")
            part = msg["parts"][0]
            if (not isinstance(part, dict) or part.get("kind") != "text" or not isinstance(part.get("text"), str)
                    or not part["text"].strip() or len(part["text"]) > 16000):
                return error(-32005, "Expected a single text part of up to 16000 characters.")
            receipt = await deliver(request, recipient, actor, {"message": part["text"]}, msg["messageId"])
            result = (task(receipt["id"], "submitted") if receipt.get("queued") else
                      message("Delivery accepted by " + recipient, str(uuid.uuid4()), "agent"))
            if not receipt.get("queued"):
                return JSONResponse(_ok(ref, result), headers=_PRIVATE)
            identity = receipt["id"]
        elif method in ("tasks/get", "tasks/cancel"):
            identity = params.get("id")
            if not isinstance(identity, str) or not re.fullmatch("[0-9a-f]{64}", identity):
                return error(-32001, "Unknown task.")
        else:
            return error(-32601, "Unsupported method.")
        if recipient not in gateway.queued:
            return error(-32001, "Unknown task.")
        store = app.state.store
        args = [identity, actor.entity, recipient, time.time() - 86400]
        condition = " WHERE id=? AND sender=? AND recipient=? AND created>=?"
        if method == "tasks/cancel":
            await audit(actor, request, "a2a_cancel_requested", recipient, actor.token_id, required=True)
            changed = await write(store, "UPDATE agent_inbox SET ciphertext=NULL,deadline=-1" + condition +
                                  " AND ciphertext IS NOT NULL AND lease IS NULL RETURNING id", args)
            if changed:
                return JSONResponse(_ok(ref, task(identity, "canceled")), headers=_PRIVATE)
        rows = await store._dataset_read(
            "SELECT ciphertext IS NULL AS done,deadline,lease IS NOT NULL AS claimed FROM agent_inbox" + condition,
            args)
        if not rows:
            return error(-32001, "Unknown task.")
        if method == "tasks/cancel":
            return error(-32002, "Only unclaimed tasks can be canceled.")
        row = rows[0]
        state = ("canceled" if row["deadline"] == -1 else "completed" if row["done"] else
                 "working" if row["claimed"] else "submitted")
        return JSONResponse(_ok(ref, task(identity, state)), headers=_PRIVATE)
