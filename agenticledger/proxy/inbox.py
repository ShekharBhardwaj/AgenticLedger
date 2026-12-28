"""Encrypted, recipient-pulled handoffs with time-limited delivery leases."""
import hashlib
import hmac
import json
import re
import time
import uuid

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from .auth import secret_env
from .dataset_store import _sql

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS agent_inbox(
       id TEXT PRIMARY KEY, sender TEXT NOT NULL, recipient TEXT NOT NULL,
       fingerprint TEXT NOT NULL, ciphertext TEXT, created DOUBLE PRECISION NOT NULL,
       lease TEXT, deadline DOUBLE PRECISION NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS inbox_delivery ON agent_inbox(recipient,created)",
    "CREATE INDEX IF NOT EXISTS inbox_age ON agent_inbox(created)",
)


async def write(store, statement, args):
    cutoff = time.time() - 86400
    purge = "DELETE FROM agent_inbox WHERE created<?"
    if hasattr(store, "_pool"):
        async with store._pool.acquire() as conn, conn.transaction():
            await conn.execute(_sql(purge), cutoff)
            return await conn.fetchrow(_sql(statement), *args)

    def apply(conn):
        conn.execute(purge, (cutoff,))
        return conn.execute(statement, args).fetchone()

    return await store._atomic(apply)


class Inbox:
    def __init__(self):
        self.key = (secret_env("AGENTICLEDGER_HANDOFF_KEY") or "").encode()
        if not self.key:
            raise ValueError("Queued handoffs require AGENTICLEDGER_HANDOFF_KEY.")
        self.cipher = Fernet(self.key)

    async def enqueue(self, store, envelope, key):
        if not key or not re.fullmatch("[A-Za-z0-9._-]{1,128}", key):
            raise HTTPException(400, "Supply an Idempotency-Key for queued delivery.")
        sender, recipient = envelope["from"], envelope["to"]
        ref = hashlib.sha256(f"{sender}/{recipient}/{key}".encode()).hexdigest()
        data = json.dumps(dict(envelope, id=ref), sort_keys=True).encode()
        fingerprint = hmac.digest(self.key, data, "sha256").hex()
        row = await write(store, """INSERT INTO agent_inbox(id,sender,recipient,fingerprint,ciphertext,created)
            VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET id=excluded.id RETURNING fingerprint""",
                          [ref, sender, recipient, fingerprint, self.cipher.encrypt(data).decode(), time.time()])
        if not hmac.compare_digest(row["fingerprint"], fingerprint):
            raise HTTPException(409, "Delivery key already used for another message.")
        return {"id": ref, "recipient": recipient, "queued": True}

    async def claim(self, store, recipient, senders):
        # `senders` of None means every queued message was permitted when it was sent.
        if senders is not None and not senders:
            return None
        now, lease = time.time(), str(uuid.uuid4())
        allowed = "" if senders is None else f" AND sender IN ({','.join('?' for _ in senders)})"
        # Competing PostgreSQL workers should claim different available
        # messages. SQLite serializes this operation in its write savepoint.
        lock = " FOR UPDATE SKIP LOCKED" if hasattr(store, "_pool") else ""
        row = await write(store, f"""UPDATE agent_inbox SET lease=?,deadline=? WHERE id=(
            SELECT id FROM agent_inbox WHERE recipient=?{allowed}
            AND ciphertext IS NOT NULL AND deadline<=? ORDER BY created,id LIMIT 1{lock})
            AND deadline<=? AND ciphertext IS NOT NULL RETURNING id,ciphertext""",
                          [lease, now + 60, recipient, *(senders or ()), now, now])
        if not row:
            return None
        try:
            envelope = json.loads(self.cipher.decrypt(row["ciphertext"].encode()))
        except InvalidToken:
            raise HTTPException(503, "Unable to decrypt queued delivery.") from None
        if envelope["to"] != recipient or envelope["id"] != row["id"] or (senders is not None and envelope["from"] not in senders):
            raise HTTPException(503, "Inconsistent queued delivery.")
        return dict(envelope, lease=lease, deadline=now + 60)

    async def ack(self, store, recipient, ref, lease):
        if not isinstance(lease, str) or len(lease) != 36:
            raise HTTPException(400, "Supply the delivery lease.")
        row = await write(store, """UPDATE agent_inbox SET ciphertext=NULL,lease=NULL
            WHERE id=? AND recipient=? AND lease=? AND deadline>? RETURNING id""",
                          [ref, recipient, lease, time.time()])
        if not row:
            raise HTTPException(409, "No active matching delivery.")
