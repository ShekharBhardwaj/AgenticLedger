"""Database coordination for admission, single-use approvals and chained audit writes."""
import datetime
import hashlib
import math
import time

from .auditchain import GENESIS, row_hash
from .dataset_store import _sql

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS managed_routes (
        name TEXT PRIMARY KEY, snapshot TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS gateway_revisions (
        version INTEGER PRIMARY KEY, created DOUBLE PRECISION NOT NULL,
        actor TEXT NOT NULL, routes TEXT NOT NULL, restored_from INTEGER,
        rule_count INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS budget_holds (
        action_id TEXT NOT NULL, bucket TEXT NOT NULL, amount DOUBLE PRECISION NOT NULL,
        expires DOUBLE PRECISION NOT NULL, PRIMARY KEY(action_id, bucket))""",
    "CREATE INDEX IF NOT EXISTS budget_holds_bucket ON budget_holds(bucket)",
    "CREATE INDEX IF NOT EXISTS budget_holds_expiry ON budget_holds(expires)",
    """CREATE TABLE IF NOT EXISTS governance_approvals (
        id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, summary TEXT NOT NULL,
        created DOUBLE PRECISION NOT NULL, expires DOUBLE PRECISION NOT NULL,
        status TEXT NOT NULL, reviewer TEXT, reason TEXT)""",
    "CREATE INDEX IF NOT EXISTS approval_expiry ON governance_approvals(expires)",
)
# What one call counts for: its recorded cost (including zero), otherwise
# the estimate stored when the provider reported no usage. Any total built
# on this must also say how much of it is estimate.
BUDGET_COST = "COALESCE(cost_usd, budget_estimate_usd)"
LEASE = 900
_COLUMNS = {"session": "session_id", "agent": "agent_name", "user": "user_id", "team": "team", "run": "run_id"}
_HOLD = "INSERT INTO budget_holds(action_id,bucket,amount,expires) VALUES (?,?,?,?)"
_LAST = "SELECT seq, row_hash FROM audit_log WHERE seq IS NOT NULL ORDER BY seq DESC LIMIT 1"
_LOG = """INSERT INTO audit_log (id,timestamp,actor_role,actor_source,actor,action,target,details,
          client,seq,prev_hash,row_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"""


class Conflict(Exception):
    """The approval has expired, changed state or belongs to another request."""


def _chain(entry, last, key):
    prev = last["row_hash"] if last else GENESIS
    item = dict(entry, seq=last["seq"] + 1 if last else 1, prev_hash=prev)
    item["row_hash"] = row_hash(prev, item, key)
    return item, [item.get(k) for k in ("id", "timestamp", "actor_role", "actor_source", "actor",
                                      "action", "target", "details", "client", "seq", "prev_hash", "row_hash")]


def _budget_query(limits, now, pg):
    # Read committed spend and outstanding estimates in one snapshot. A capture
    # replaces its own hold even before its worker has deleted the lease.
    parts, args, buckets = [], [], []
    midnight = int(now // 86400) * 86400
    for position, (kind, value, cap) in enumerate(limits):
        daily = kind not in ("session", "run")
        ref = f"{kind}:{midnight if daily else 0}:{value}"
        bucket = hashlib.sha256(ref.encode()).hexdigest()
        buckets.append(bucket)
        if kind == "run":
            ceiling = "(SELECT budget_usd FROM labels WHERE scope='run' AND ref_id=?)"
            args.append(value)
        else:
            ceiling = "CAST(? AS DOUBLE PRECISION)"
            args.append(cap)
        where = "status_code=200"
        if kind != "daily":
            where += f" AND {_COLUMNS[kind]}=?"
            args.append(value)
        if daily:
            where += " AND timestamp>=?"
            args.append(datetime.datetime.fromtimestamp(midnight, datetime.timezone.utc) if pg else midnight)
        parts.append(f"""SELECT {position} AS ordinal, {ceiling} AS cap,
            (SELECT COALESCE(SUM({BUDGET_COST}),0) FROM llm_calls WHERE {where}) AS spent,
            (SELECT COALESCE(SUM(h.amount),0) FROM budget_holds h WHERE h.bucket=? AND h.expires>?
             AND NOT EXISTS (SELECT 1 FROM llm_calls c WHERE c.action_id=h.action_id)) AS held""")
        args.extend([bucket, now])
    return " UNION ALL ".join(parts) + " ORDER BY ordinal", args, buckets


async def daily_snapshot(store, cap, now):
    query, args, _ = _budget_query([("daily", "*", cap)], now, hasattr(store, "_pool"))
    row, = await store._dataset_read(query, args)
    return {name: round(row[name], 8) for name in ("cap", "spent", "held")}


def _check(rows, limits, buckets, action, amount, now):
    holds = []
    for row, (kind, _, _), bucket in zip(rows, limits, buckets, strict=True):
        if row["cap"] is None:
            continue
        if (amount is None or not math.isfinite(amount) or amount < 0
                or round(row["spent"] + row["held"] + amount, 8) > row["cap"]):
            return kind, []
        holds.append((action, bucket, amount, now + LEASE))
    return None, holds


class SQLiteGovernance:
    async def update_route(self, name, update):
        def write(conn):
            row = conn.execute("SELECT snapshot FROM managed_routes WHERE name=?", (name,)).fetchone()
            snapshot, result = update(row[0] if row else None)
            conn.execute("""INSERT INTO managed_routes VALUES (?,?) ON CONFLICT(name)
                          DO UPDATE SET snapshot=excluded.snapshot""", (name, snapshot))
            return result
        return await self._atomic(write)

    async def _atomic(self, operation):
        # A single aiosqlite worker turn prevents unrelated writes on the same
        # connection from committing midway. Acquire the file lock before reading.
        def write():
            conn = self._db._conn
            conn.execute("SAVEPOINT governance_write")
            try:
                conn.execute("UPDATE budget_holds SET expires=expires WHERE 0")
                return operation(conn)
            except Exception:
                conn.execute("ROLLBACK TO governance_write")
                raise
            finally:
                conn.execute("RELEASE governance_write")
        result = await self._db._execute(write)
        await self._db.commit()
        return result

    async def reserve_budget(self, limits, action, amount):
        def reserve(conn):
            now = time.time()
            sql, args, buckets = _budget_query(limits, now, False)
            conn.execute("DELETE FROM budget_holds WHERE expires<=?", (now,))
            failed, holds = _check(conn.execute(sql, args), limits, buckets, action, amount, now)
            conn.executemany(_HOLD, holds)
            return failed, bool(holds)
        return await self._atomic(reserve)

    async def update_hold(self, action, release):
        if release:
            await self._db.execute("DELETE FROM budget_holds WHERE action_id=?", (action,))
        else:
            await self._db.execute("UPDATE budget_holds SET expires=? WHERE action_id=?", (time.time() + LEASE, action))
        await self._db.commit()

    async def append_audit(self, entry, change):
        def append(conn):
            if change:
                now = time.time()
                conn.execute("DELETE FROM governance_approvals WHERE expires<=?", (now,))
                if conn.execute(*change).rowcount != 1:
                    raise Conflict
            item, values = _chain(entry, conn.execute(_LAST).fetchone(), self.audit_hmac_key)
            conn.execute(_LOG, values)
            return item
        return await self._atomic(append)


class PostgresGovernance:
    async def update_route(self, name, update):
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(9766,hashtext($1))", name)
            old = await conn.fetchval("SELECT snapshot FROM managed_routes WHERE name=$1", name)
            snapshot, result = update(old)
            await conn.execute("""INSERT INTO managed_routes VALUES ($1,$2) ON CONFLICT(name)
                              DO UPDATE SET snapshot=excluded.snapshot""", name, snapshot)
            return result

    async def reserve_budget(self, limits, action, amount):
        async with self._pool.acquire() as conn, conn.transaction():
            # Acquire overlapping buckets in one stable order, then read a fresh snapshot.
            for key in sorted(f"{k}:{v}" for k, v, _ in limits):
                await conn.execute("SELECT pg_advisory_xact_lock(9762,hashtext($1))", key)
            now = time.time()
            sql, args, buckets = _budget_query(limits, now, True)
            await conn.execute("DELETE FROM budget_holds WHERE expires<=$1", now)
            rows = await conn.fetch(_sql(sql), *args)
            failed, holds = _check(rows, limits, buckets, action, amount, now)
            if holds:
                await conn.executemany(_sql(_HOLD), holds)
            return failed, bool(holds)

    async def update_hold(self, action, release):
        if release:
            await self._pool.execute("DELETE FROM budget_holds WHERE action_id=$1", action)
        else:
            await self._pool.execute("UPDATE budget_holds SET expires=$1 WHERE action_id=$2", time.time() + LEASE, action)

    async def append_audit(self, entry, change):
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(9763,1)")
            if change:
                await conn.execute("DELETE FROM governance_approvals WHERE expires<=$1", time.time())
                sql, args = change
                if not (await conn.execute(_sql(sql), *args)).endswith(" 1"):
                    raise Conflict
            item, values = _chain(entry, await conn.fetchrow(_LAST), self.audit_hmac_key)
            await conn.execute(_sql(_LOG), *values)
            return item
