"""Immutable dataset revisions. Linked cases follow the source call's lifetime."""
import json
import sqlite3

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS eval_versions (
        dataset_id TEXT NOT NULL, version INTEGER NOT NULL, name TEXT NOT NULL,
        project TEXT, tags TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL,
        created_by TEXT NOT NULL, original_count INTEGER NOT NULL, thresholds TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (dataset_id, version)
    )""",
    """CREATE TABLE IF NOT EXISTS eval_cases (
        dataset_id TEXT NOT NULL, version INTEGER NOT NULL, position_in_set INTEGER NOT NULL,
        action_id TEXT REFERENCES llm_calls(action_id) ON DELETE CASCADE,
        verified INTEGER NOT NULL, document TEXT NOT NULL,
        PRIMARY KEY (dataset_id, version, position_in_set),
        FOREIGN KEY (dataset_id, version) REFERENCES eval_versions(dataset_id, version) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS eval_cases_source_idx ON eval_cases(action_id)",
)


class VersionConflict(Exception):
    """A writer changed the revision or an input disappeared."""


def _sql(query):
    for index in range(1, query.count("?") + 1):
        query = query.replace("?", f"${index}", 1)
    return query


_VERSION = """INSERT INTO eval_versions
    (dataset_id, version, name, project, tags, created_at, created_by, original_count, thresholds)
    SELECT ?,?,?,?,?,?,?,?,?
    WHERE COALESCE((SELECT MAX(version) FROM eval_versions WHERE dataset_id=?), 0)=?
    ON CONFLICT DO NOTHING"""
_CASE = """INSERT INTO eval_cases
    (dataset_id,version,position_in_set,action_id,verified,document) VALUES (?,?,?,?,?,?)"""
_DELETE = """DELETE FROM eval_versions WHERE dataset_id=?
    AND (SELECT MAX(version) FROM eval_versions WHERE dataset_id=?)=?"""


def _rows(data):
    did, rev, cases = data["dataset_id"], data["version"], data["cases"]
    header = (did, rev, data["name"], data["project"], json.dumps(data["tags"]),
              data["created_at"], data["created_by"], len(cases),
              json.dumps(data.get("thresholds", {}), allow_nan=False), did, rev - 1)
    return header, [(did, rev, i, case.get("action_id"), int(bool(case.get("verified_by"))),
                     json.dumps(case, allow_nan=False)) for i, case in enumerate(cases)]


_REPORT_FIELDS = """SELECT c.action_id, c.session_id, c.parent_action_id, c.framework,
                    c.model_id, c.provider, c.content, c.tool_calls, c.latency_ms,
                    c.cost_usd, c.stop_reason, c.error_detail, c.status_code FROM llm_calls c """


class DatasetReads:
    async def dataset_versions(self, dataset_id=None):
        where = ("v.dataset_id=?" if dataset_id else
                 "v.version=(SELECT MAX(version) FROM eval_versions WHERE dataset_id=v.dataset_id)")
        order = "v.version DESC" if dataset_id else "v.created_at DESC"
        query = f"""SELECT v.*,
            (SELECT COUNT(*) FROM eval_cases c WHERE c.dataset_id=v.dataset_id AND c.version=v.version) AS case_count,
            (SELECT COUNT(*) FROM eval_cases c WHERE c.dataset_id=v.dataset_id AND c.version=v.version
             AND c.verified=1) AS verified_count
            FROM eval_versions v WHERE {where} ORDER BY {order}"""
        rows = await self._dataset_read(query, [dataset_id] if dataset_id else [])
        return [dict(row, tags=json.loads(row["tags"]), thresholds=json.loads(row["thresholds"])) for row in rows]

    async def dataset_cases(self, dataset_id, version):
        rows = await self._dataset_read(
            "SELECT document FROM eval_cases WHERE dataset_id=? AND version=? ORDER BY position_in_set",
            [dataset_id, version])
        return [json.loads(row["document"]) for row in rows]

    async def dataset_members(self, dataset_id=None):
        # Re-check filing after project edits, without reading prompts or expected answers.
        query = """SELECT DISTINCT e.dataset_id, c.session_id, c.run_id, c.app_id
                   FROM eval_cases e JOIN llm_calls c ON c.action_id=e.action_id"""
        if dataset_id:
            query += " WHERE e.dataset_id=?"
        return await self._dataset_read(query, [dataset_id] if dataset_id else [])

    async def matching_datasets(self, ids):
        matches = set()
        for start in range(0, len(ids), 400):
            batch = ids[start:start + 400]
            marks = ",".join("?" for _ in batch)
            rows = await self._dataset_read(
                f"""SELECT DISTINCT dataset_id, version FROM eval_cases
                    WHERE verified=1 AND action_id IN ({marks})""", batch)
            matches.update((r["dataset_id"], r["version"]) for r in rows)
        return matches

    async def regression_originals(self, dataset_id, version):
        rows = await self._dataset_read(
            _REPORT_FIELDS + """JOIN eval_cases e ON e.action_id=c.action_id
            WHERE e.dataset_id=? AND e.version=? AND e.verified=1""", [dataset_id, version])
        self._parse_tools(rows)
        return {row["action_id"]: row for row in rows}

    async def dataset_report_calls(self, job_id, replay_session_id):
        # A thousand long prompt histories can dwarf the actual evaluation.
        # Fetch the answer and grading fields only, including any unattached
        # result saved immediately before an interruption.
        originals = await self._dataset_read(
            _REPORT_FIELDS + "JOIN replay_steps s ON s.original_action_id=c.action_id WHERE s.job_id=?", [job_id])
        copies = await self._dataset_read(
            _REPORT_FIELDS + "WHERE c.session_id=? AND c.framework='replay'", [replay_session_id])
        self._parse_tools(originals + copies)
        return originals, copies

    @staticmethod
    def _parse_tools(rows):
        for row in rows:
            if isinstance(row["tool_calls"], str) and row["tool_calls"]:
                row["tool_calls"] = json.loads(row["tool_calls"])

    async def dataset_replayable(self, dataset_id, version, action_id):
        rows = await self._dataset_read(
            """SELECT 1 FROM eval_cases WHERE dataset_id=? AND version=?
               AND action_id=? AND verified=1""", [dataset_id, version, action_id])
        return bool(rows)

    async def dataset_inputs(self, ids):
        rows = []
        for start in range(0, len(ids), 400):
            batch = ids[start:start + 400]
            marks = ",".join("?" for _ in batch)
            rows.extend(await self._dataset_read(
                f"""SELECT action_id,session_id,run_id,app_id,framework,stop_reason,provider,
                    tokens_in,tokens_out,cache_read_tokens,cache_write_tokens,cache_write_1h_tokens,
                    cost_usd,error_detail,
                    CASE WHEN CAST(messages AS TEXT) IN ('[]','null','') THEN 0 ELSE 1 END AS messages
                    FROM llm_calls WHERE action_id IN ({marks})""", batch))
        return rows


class SQLiteDatasets(DatasetReads):
    async def _dataset_read(self, query, args):
        async with self._db.execute(query, args) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def save_dataset(self, data):
        header, rows = _rows(data)

        def write():
            # Like erasure, the entire savepoint runs in a single aiosqlite worker turn.
            conn = self._db._conn
            conn.execute("SAVEPOINT dataset_write")
            try:
                if not conn.execute(_VERSION, header).rowcount:
                    raise VersionConflict()
                conn.executemany(_CASE, rows)
            except Exception:
                conn.execute("ROLLBACK TO dataset_write")
                raise
            finally:
                conn.execute("RELEASE dataset_write")
        try:
            await self._db._execute(write)
            await self._db.commit()
        except sqlite3.IntegrityError as exc:
            raise VersionConflict() from exc

    async def delete_dataset(self, dataset_id, version):
        cur = await self._db.execute(_DELETE, (dataset_id, dataset_id, version))
        await self._db.commit()
        return cur.rowcount > 0


class PostgresDatasets(DatasetReads):
    async def _dataset_read(self, query, args):
        return [dict(r) for r in await self._pool.fetch(_sql(query), *args)]

    async def save_dataset(self, data):
        import asyncpg
        header, rows = _rows(data)
        try:
            async with self._pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", data["dataset_id"])
                if not await conn.fetchval(_sql(_VERSION) + " RETURNING version", *header):
                    raise VersionConflict()
                await conn.executemany(_sql(_CASE), rows)
        except asyncpg.ForeignKeyViolationError as exc:
            raise VersionConflict() from exc

    async def delete_dataset(self, dataset_id, version):
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", dataset_id)
            return await conn.execute(_sql(_DELETE), dataset_id, dataset_id, version) != "DELETE 0"
