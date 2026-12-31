"""
Storage backends for Agentic Ledger.

Store.connect(dsn) returns the right backend based on the DSN prefix:

  sqlite:///agenticledger.db   → SQLite  (zero setup, great for development)
  postgresql://...           → Postgres (recommended for production)

Schema is created automatically on first connect. New columns are added
non-destructively so existing databases survive upgrades.
"""

import asyncio
import contextlib
import datetime
import datetime as _dt
import decimal as _decimal
import json
import sys
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from functools import cache
from typing import Any, Optional

from . import agent_checks, dataset_store, governance_store, inbox, platform_admin
from .governance_store import BUDGET_COST
from .history import ONE_PERSON, Cursor, History, hidden_members, history_sql, mine
from .normalize import CanonicalRequest, CanonicalResponse, with_system_prompt
from .pricing import has_price, price_evidence

_MIGRATION_COLUMNS = [
    ("user_id",          "TEXT"),
    ("agent_name",       "TEXT"),
    ("app_id",           "TEXT"),
    ("parent_action_id", "TEXT"),
    ("environment",      "TEXT"),
    ("system_prompt",    "TEXT"),
    ("temperature",      "REAL"),
    ("max_tokens",       "INTEGER"),
    ("tool_results",     "TEXT"),   # JSON
    ("cost_usd",         "REAL"),
    ("budget_estimate_usd", "REAL"),
    ("handoff_from",     "TEXT"),
    ("handoff_to",       "TEXT"),
    ("status_code",      "INTEGER"),
    ("error_detail",     "TEXT"),
    ("cache_read_tokens",  "INTEGER"),
    ("cache_write_tokens", "INTEGER"),
    ("cache_write_1h_tokens", "INTEGER"),
    ("reasoning_tokens", "INTEGER"),
    ("pricing_evidence", "TEXT"),
    ("thinking",           "TEXT"),
    ("framework",          "TEXT"),
    ("thread_id",          "TEXT"),
    ("step_index",         "INTEGER"),
    ("turn_index",         "INTEGER"),
    ("prev_action_id",     "TEXT"),
    ("run_id",             "TEXT"),
    ("iteration",          "INTEGER"),
    ("loop_flags",         "TEXT"),   # JSON list of flags raised by THIS call
    ("team",               "TEXT"),   # ingest-token (team card) attribution
    # Whose key made the call. With it, user_id is that person's own name, and what
    # the caller wrote instead is kept beside it. Without it, user_id is only a claim.
    ("person_id",          "TEXT"),
    ("user_label",         "TEXT"),
]

# One meaning of "spend" for every total, the same one the budget walls use:
# each call counts once, at its recorded cost, or at its stored estimate when
# the provider reported no usage. _ESTIMATED_SQL is that estimated part, so a
# reader can always tell it from recorded cost. A call with neither is
# unpriced and stays out of the total.
_UNPRICED_SQL = """SUM(CASE WHEN cost_usd IS NULL AND budget_estimate_usd IS NULL
                         AND COALESCE(error_detail, '') NOT LIKE 'blocked:%'
                      THEN 1 ELSE 0 END)"""
_SPEND_SQL = f"SUM(COALESCE({BUDGET_COST}, 0))"
_ESTIMATED_SQL = "SUM(CASE WHEN cost_usd IS NULL THEN COALESCE(budget_estimate_usd, 0) ELSE 0 END)"

# Shared run-aggregation projection — one template so the backends can't
# drift apart; only the distinct-model aggregation differs by dialect.
# promise_seen = a completion-promise flag was observed on any call in the
# run (the runner-visible "loop is done" signal).
_RUN_AGGREGATE_COLUMNS_BASE = """
                run_id,
                MAX(iteration)                AS iterations,
                COUNT(*)                      AS call_count,
                SUM(CASE WHEN cost_usd IS NULL AND budget_estimate_usd IS NULL
                         AND COALESCE(error_detail, '') NOT LIKE 'blocked:%'
                      THEN 1 ELSE 0 END) AS unpriced_calls,
                COUNT(DISTINCT session_id)    AS session_count,
                MIN(timestamp)                AS started_at,
                MAX(timestamp)                AS last_call_at,
                SUM(COALESCE(cost_usd, budget_estimate_usd, 0)) AS total_cost_usd,
                SUM(CASE WHEN cost_usd IS NULL THEN COALESCE(budget_estimate_usd, 0) ELSE 0 END) AS estimated_cost_usd,
                SUM(COALESCE(tokens_in, 0))   AS total_tokens_in,
                SUM(COALESCE(tokens_out, 0))  AS total_tokens_out,
                MAX(framework)                AS framework,
                MAX(app_id)                   AS app_id,
                {person}                      AS person_id,
                {models_agg}                  AS models,
                SUM(CASE WHEN loop_flags LIKE '%repeat_tool_call%' OR loop_flags LIKE '%step_budget_exceeded%' THEN 1 ELSE 0 END) AS flagged_calls,
                MAX(CASE WHEN loop_flags LIKE '%completion_promise%' THEN 1 ELSE 0 END) AS promise_seen
"""
_RUN_AGGREGATE_COLUMNS = _RUN_AGGREGATE_COLUMNS_BASE.format(
    models_agg="GROUP_CONCAT(DISTINCT model_id)", person=ONE_PERSON)
_RUN_AGGREGATE_COLUMNS_PG = _RUN_AGGREGATE_COLUMNS_BASE.format(
    models_agg="STRING_AGG(DISTINCT model_id, ',')", person=ONE_PERSON)


@cache
def _pg_casefold_map() -> str:
    """Older PostgreSQL versions lack Unicode casefold. Send one compact
    JSONB parameter per filtered query, independent of the ledger size."""
    return json.dumps({ch: ch.casefold() for ch in map(chr, range(sys.maxunicode + 1))
                       if ch != ch.casefold()}, ensure_ascii=False, separators=(",", ":"))


def _search_sql(query: str, limit: int, *, pg: bool, filters: dict, projects) -> tuple[str, list]:
    """Filter and limit in one snapshot. Only the requested page of call
    bodies leaves the database. Match parent names separately from IDs:
    a visible call can belong to a run filed under another project."""
    args: list[Any] = []

    def bind(value):
        args.append(value)
        return ("$" if pg else "?") + str(len(args))

    pattern = bind(f"%{query}%")
    cap = bind(limit)
    folds = bind(_pg_casefold_map()) if pg and filters else None

    def contains(field, needle):
        # Native ASCII path for common IDs. Non-ASCII values must match
        # Python casefold (including expansions such as ß -> ss).
        if pg:
            return f"""strpos(CASE WHEN octet_length({field}) <> length({field}) THEN
                (SELECT string_agg(COALESCE({folds}::jsonb ->> ch, ch), '' ORDER BY ord)
                 FROM unnest(string_to_array({field}, NULL)) WITH ORDINALITY AS u(ch, ord))
                ELSE lower({field} COLLATE "C") END, {needle}) > 0"""
        return f"""instr(CASE WHEN length(CAST({field} AS BLOB)) <> length({field})
                        THEN casefold({field}) ELSE lower({field}) END, {needle}) > 0"""

    def binding(app):
        # As in get_project_rules(), the most recent binding for an app wins.
        return f"""(SELECT b.ref_id FROM labels b WHERE b.scope = 'project'
                    AND b.name = {app} ORDER BY b.updated_at DESC, b.ref_id DESC LIMIT 1)"""

    where = []
    joins = ""
    for key, field in (("agent", "agent_name"), ("model", "model_id")):
        if key in filters:
            where.append(contains(f"c.{field}", bind(filters[key].casefold())))

    if projects is not None or "project" in filters:
        joins = f"""
            LEFT JOIN labels s ON s.scope = 'session' AND s.ref_id = c.session_id
            LEFT JOIN labels r ON r.scope = 'run' AND r.ref_id = c.run_id
            LEFT JOIN labels p ON p.scope = 'project' AND p.ref_id =
                CASE WHEN c.app_id IS NOT NULL THEN {binding("c.app_id")} END"""
        # A call with no session uses its run as its own label.
        project = """COALESCE(CASE WHEN NULLIF(c.session_id, '') IS NULL
                              THEN r.project ELSE s.project END, p.ref_id, r.project)"""
        if projects is not None:
            allowed = (f"= ANY({bind(list(projects))}::text[])" if pg else
                       f"IN (SELECT value FROM json_each({bind(json.dumps(list(projects)))}))")
            where.append(f"({project} {allowed} OR {mine('c.person_id')} {allowed})")
        if "project" in filters:
            where.append(contains(project, bind(filters["project"].casefold())))

    for key, kind in (("run", "run"), ("trace", "session"), ("session", "session")):
        if key not in filters:
            continue
        needle = bind(filters[key].casefold())
        column = f"{kind}_id"
        names = (f"SELECT label.ref_id FROM labels label WHERE label.scope = '{kind}' "
                 f"AND {contains('label.name', needle)}")
        if projects is not None:
            # Only matching labels need their parent's aggregate filing keys.
            # This subquery is independent of the outer calls, even when many
            # matches share a parent. Equalities use the session/run indexes.
            parent = f"FROM llm_calls x WHERE x.{column} = label.ref_id"
            filing = binding(f"(SELECT MAX(x.app_id) {parent})")
            if kind == "session":
                filing += f""", (SELECT h.project FROM labels h WHERE h.scope = 'run'
                                 AND h.ref_id = (SELECT MAX(x.run_id) {parent}))"""
            hidden = hidden_members(kind, "= label.ref_id", allowed)
            owner = mine(f"(SELECT MAX(x.person_id) {parent})")
            names += (f" AND (COALESCE(label.project, {filing}) {allowed} OR {owner} {allowed})"
                      f" AND NOT EXISTS ({hidden})")
        where.append(f"({contains(f'c.{column}', needle)} OR c.{column} IN ({names}))")

    fields = ["content", "agent_name", "user_id", "system_prompt",
              "messages::text" if pg else "messages"]
    op = "ILIKE" if pg else "LIKE"
    text = " OR ".join(f"c.{field} {op} {pattern}" for field in fields)
    if where:
        # PG otherwise reorders AND and converts every JSONB body to text
        # even for calls that a cheap metadata filter would have excluded.
        metadata = " AND ".join(where)
        text = (f"CASE WHEN {metadata} THEN ({text}) ELSE FALSE END" if pg else
                f"({text}) AND {metadata}")
    return (f"SELECT c.* FROM llm_calls c {joins} WHERE {text} "
            f"ORDER BY c.timestamp DESC LIMIT {cap}", args)


# An HTTP 200 stream may have failed after its headers. Mirror stream.call_failed
# for both backends, including a budget warning preceding the stream error.
_ERROR_COUNT_SQL = """SUM(CASE WHEN
    error_detail LIKE 'stream!_error:%' ESCAPE '!'
    OR error_detail LIKE 'budget!_warning:%; stream!_error:%' ESCAPE '!'
    OR (status_code != 200 AND (error_detail IS NULL OR (
        error_detail NOT LIKE 'blocked:%' AND error_detail NOT LIKE 'transient:%'
        AND error_detail NOT LIKE 'probe:%')))
    THEN 1 ELSE 0 END)"""


# Cover grouping and page selection without fetching prompt bodies. Install
# only after legacy run_id and iteration columns have been migrated.
_HISTORY_INDEXES = (
    "CREATE INDEX IF NOT EXISTS llm_calls_session_time_idx "
    "ON llm_calls(session_id, timestamp) WHERE session_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS llm_calls_run_time_idx "
    "ON llm_calls(run_id, timestamp, iteration) WHERE run_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS llm_calls_replay_parent_idx "
    "ON llm_calls(parent_action_id) WHERE framework = 'replay'",
    "CREATE INDEX IF NOT EXISTS labels_binding_idx "
    "ON labels(scope, name, updated_at DESC, ref_id DESC)",
    # The composite index also covers lookups by session alone.
    "DROP INDEX IF EXISTS llm_calls_session_idx",
)


_SESSION_COLUMNS = f"""
                session_id,
                COUNT(*)         AS call_count,
                {_UNPRICED_SQL} AS unpriced_calls,
                MIN(timestamp)   AS started_at,
                MAX(timestamp)   AS last_call_at,
                SUM(latency_ms)  AS total_latency_ms,
                SUM(tokens_in)   AS total_tokens_in,
                SUM(tokens_out)  AS total_tokens_out,
                SUM({BUDGET_COST}) AS total_cost_usd,
                {_ESTIMATED_SQL} AS estimated_cost_usd,
                MAX(model_id)    AS model_id,
                MAX(agent_name)  AS agent_name,
                MAX(user_id)     AS user_id,
                MAX(environment) AS environment,
                MAX(team)        AS team,
                MAX(app_id)      AS app_id,
                {ONE_PERSON}     AS person_id,
                MAX(run_id)      AS run_id,
                {_ERROR_COUNT_SQL} AS error_count,
                SUM(CASE WHEN error_detail LIKE 'blocked:%' OR error_detail = 'output withheld by gateway'
                         THEN 1 ELSE 0 END) AS blocked_count
"""


# All filing keys, with no history display limit. Include traces captured
# entirely via hooks or telemetry, even when there were no model calls.
_SESSION_FILING_KEYS = """
    SELECT session_id, MAX(app_id) AS app_id, MAX(run_id) AS run_id
    FROM (
        SELECT session_id, app_id, run_id FROM llm_calls
        UNION ALL SELECT session_id, NULL, NULL FROM agent_events
        UNION ALL SELECT session_id, NULL, NULL FROM tool_executions
        UNION ALL SELECT session_id, NULL, run_id FROM gateway_tool_calls
    ) records
    WHERE session_id IS NOT NULL GROUP BY session_id
"""


def _retention_deletes(*, pg: bool) -> dict[str, str]:
    """A tool result can arrive well after the call that supplied its arguments.
    Expire that copy with either parent. OTLP-only rows use their own time."""
    seconds = "$1" if pg else "?1"  # tool timestamps are unix seconds on both stores
    cutoff = "to_timestamp($1)" if pg else seconds
    expired = f"SELECT action_id FROM llm_calls WHERE timestamp < {cutoff}"
    return {
        "tools_deleted": f"DELETE FROM tool_executions WHERE timestamp < {seconds} "
                         f"OR issued_by_action_id IN ({expired}) OR resolved_by_action_id IN ({expired})",
        "gateway_calls_deleted": f"DELETE FROM gateway_tool_calls WHERE timestamp < {seconds}",
        "events_deleted": f"DELETE FROM agent_events WHERE timestamp < {cutoff}",
        "calls_deleted": f"DELETE FROM llm_calls WHERE timestamp < {cutoff}",
    }


def _record_deletes(*, user: bool, pg: bool) -> dict[str, str]:
    """Statements in dependency order. Only action links establish
    ownership of a tool execution when several users share a session."""
    # Never follow ordinary agent handoffs. Replay copies created before
    # user attribution have no user_id. A newer copy has the same owner.
    param = "$1" if pg else "?1"
    sessions = ("session_id = ANY($1::text[])" if pg else
                "session_id IN (SELECT value FROM json_each(?1))")
    match = f"user_id = {param}" if user else sessions
    actions = f"""
        WITH RECURSIVE owned(action_id, user_id) AS (
            SELECT action_id, user_id FROM llm_calls WHERE {match}
            UNION
            SELECT r.action_id, o.user_id FROM llm_calls r
            JOIN owned o ON r.parent_action_id = o.action_id
            WHERE r.framework = 'replay' AND (r.user_id IS NULL OR r.user_id = o.user_id)
        ) SELECT action_id FROM owned"""
    tools = f"issued_by_action_id IN ({actions}) OR resolved_by_action_id IN ({actions})"
    if not user:
        tools += f" OR {sessions}"
    statements = {"tools_deleted": f"DELETE FROM tool_executions WHERE {tools}"}
    # A gateway record names its session and user itself, from the caller's labels.
    statements["gateway_calls_deleted"] = f"DELETE FROM gateway_tool_calls WHERE {match}"
    if not user:
        statements["events_deleted"] = f"DELETE FROM agent_events WHERE {sessions}"
    statements["calls_deleted"] = f"DELETE FROM llm_calls WHERE action_id IN ({actions})"
    if user:
        # Someone else's call that named this user stays, without the name.
        statements["labels_cleared"] = f"UPDATE llm_calls SET user_label = NULL WHERE user_label = {param}"
        statements["gateway_labels_cleared"] = f"UPDATE gateway_tool_calls SET user_label = NULL WHERE user_label = {param}"
    return statements


# Per-iteration projection for the Loop Lens iteration ribbon.
_ITERATION_AGGREGATE_COLUMNS = f"""
                iteration,
                COUNT(*)                      AS call_count,
                {_UNPRICED_SQL} AS unpriced_calls,
                COUNT(DISTINCT session_id)    AS session_count,
                MIN(timestamp)                AS started_at,
                MAX(timestamp)                AS last_call_at,
                {_SPEND_SQL} AS cost_usd,
                {_ESTIMATED_SQL} AS estimated_cost_usd,
                SUM(COALESCE(tokens_in, 0))   AS tokens_in,
                SUM(COALESCE(tokens_out, 0))  AS tokens_out,
                SUM(COALESCE(cache_read_tokens, 0)) AS cache_read_tokens,
                SUM(CASE WHEN loop_flags LIKE '%repeat_tool_call%' OR loop_flags LIKE '%step_budget_exceeded%' THEN 1 ELSE 0 END) AS flagged_calls,
                {_ERROR_COUNT_SQL}   AS error_calls,
                SUM(CASE WHEN error_detail LIKE 'blocked:%' OR error_detail = 'output withheld by gateway'
                         THEN 1 ELSE 0 END)   AS blocked_calls,
                MAX(session_id)               AS session_id
"""


# Drill-down projection behind the flagged-calls count — enough context to
# explain each flag without shipping full message bodies.
_FLAGGED_CALL_COLUMNS = (
    "action_id, session_id, thread_id, iteration, step_index, "
    "loop_flags, tool_calls, model_id, timestamp"
)


class _SQLiteLatency:
    """One exact nearest-rank sample per SQLite group, on its worker thread.

    The SQL filter admits only successful calls with recorded latency. The
    group is released before the next one, and only three numbers cross back
    to the event loop. PostgreSQL keeps its native continuous percentiles.
    """

    def __init__(self):
        self.values = []

    def step(self, latency):
        self.values.append(latency)

    def finalize(self):
        self.values.sort()
        n = len(self.values)
        return json.dumps([self.values[(p * n - 1) // 100] for p in (50, 95, 99)])


def _sqlite_connection(*args, **kwargs):
    # Register on the aiosqlite worker at connection creation. Its public
    # create_function API only supports scalar functions.
    import sqlite3
    conn = sqlite3.Connection(*args, **kwargs)
    conn.create_aggregate("report_latency", 1, _SQLiteLatency)
    conn.create_function("casefold", 1, lambda s: s.casefold() if s else s, deterministic=True)
    return conn


_PROJECT_ASSIGNMENTS = """
    SELECT scope, ref_id, project FROM labels
    WHERE scope IN ('session', 'run') AND project IS NOT NULL
"""


def _report_where(pg: bool, scoped: bool) -> str:
    if pg:
        return "timestamp >= $1" + (" AND session_id = ANY($2::text[])" if scoped else "")
    # One array binding even when a project exceeds SQLite's variable limit.
    return "timestamp >= ?" + (" AND session_id IN (SELECT value FROM json_each(?))" if scoped else "")


_UNPRICED_CALLS = """
    SELECT action_id, model_id, provider, tokens_in, tokens_out, cache_read_tokens,
           cache_write_tokens, cache_write_1h_tokens, reasoning_tokens, pricing_evidence
    FROM llm_calls WHERE cost_usd IS NULL AND
        (tokens_in IS NOT NULL OR tokens_out IS NOT NULL OR cache_read_tokens > 0 OR cache_write_tokens > 0)
"""


def _repriced_calls(rows, price) -> list[tuple]:
    updates = []
    for row in rows:
        prior = json.loads(row["pricing_evidence"] or "{}")
        model = row["model_id"]
        if not has_price(model):
            model = prior.get("model_id") or model
        cost = price(model, row["tokens_in"], row["tokens_out"], row["cache_read_tokens"],
                     row["cache_write_tokens"], row["provider"],
                     cache_write_1h_tokens=row["cache_write_1h_tokens"])
        if cost is None:
            continue
        req = CanonicalRequest(messages=[], timestamp=0, model_id=model, provider=row["provider"])
        resp = CanonicalResponse(
            content=None, tool_calls=None, stop_reason=None, latency_ms=0, cost_usd=cost,
            tokens_in=row["tokens_in"], tokens_out=row["tokens_out"],
            cache_read_tokens=row["cache_read_tokens"], cache_write_tokens=row["cache_write_tokens"],
            cache_write_1h_tokens=row["cache_write_1h_tokens"], reasoning_tokens=row["reasoning_tokens"],
        )
        updates.append((cost, json.dumps(price_evidence(req, resp)), row["action_id"]))
    return updates


def _report_sessions_sql(*, pg: bool, totals: bool, scoped: bool, projects=None) -> str:
    # A scoped export resolves the same filing keys but has no projects table.
    extra = f"""
        , COUNT(*) AS call_count,
          {_UNPRICED_SQL} AS unpriced_calls, {_SPEND_SQL} AS cost_usd,
          {_ESTIMATED_SQL} AS estimated_cost_usd,
          {_ERROR_COUNT_SQL} AS error_count,
          SUM(CASE WHEN error_detail LIKE 'blocked:%' OR error_detail = 'output withheld by gateway' THEN 1 ELSE 0 END) AS blocked_count
    """ if totals else ""
    having = ""
    if projects is not None:
        allowed = (f"= ANY(${3 if scoped else 2}::text[])" if pg else
                   f"IN (SELECT value FROM json_each(?{3 if scoped else 2}))")
        hidden = hidden_members("session", "= llm_calls.session_id", allowed)
        having = f"HAVING NOT EXISTS ({hidden})"
    return f"""
        SELECT session_id, MAX(app_id) AS app_id, MAX(run_id) AS run_id, {ONE_PERSON} AS person_id {extra}
        FROM llm_calls WHERE {_report_where(pg, scoped)} AND session_id IS NOT NULL
        GROUP BY session_id {having}"""


def _report_queries(*, pg: bool, scoped: bool, tz_offset_minutes: int, models_only: bool):
    """Each result is grouped by the database, including latency. CSV
    needs one query. The full report adds daily, agent and team breakdowns."""
    where = _report_where(pg, scoped)
    if pg:
        day = (f"to_char((timestamp + make_interval(mins => {int(tz_offset_minutes)})) "
               "AT TIME ZONE 'UTC', 'YYYY-MM-DD')")
        latency = "percentile_cont(ARRAY[0.50, 0.95, 0.99]) WITHIN GROUP (ORDER BY latency_ms)"
    else:
        day = f"date(timestamp + {int(tz_offset_minutes) * 60}, 'unixepoch')"
        latency = "report_latency(latency_ms)"
    latency += " FILTER (WHERE status_code = 200 AND latency_ms IS NOT NULL) AS latency"
    counts = f"""
        {_UNPRICED_SQL} AS unpriced_calls,
        COUNT(*) AS call_count, {_SPEND_SQL} AS cost_usd,
        {_ESTIMATED_SQL} AS estimated_cost_usd"""
    tokens = """
        SUM(COALESCE(tokens_in, 0)) AS tokens_in,
        SUM(COALESCE(tokens_out, 0)) AS tokens_out,
        SUM(COALESCE(cache_read_tokens, 0)) AS cache_read_tokens,
        SUM(COALESCE(cache_write_tokens, 0)) AS cache_write_tokens,
        SUM(COALESCE(cache_write_1h_tokens, 0)) AS cache_write_1h_tokens,
        SUM(COALESCE(reasoning_tokens, 0)) AS reasoning_tokens"""
    blocked = "SUM(CASE WHEN error_detail LIKE 'blocked:%' OR error_detail = 'output withheld by gateway' THEN 1 ELSE 0 END)"
    errors = f"{_ERROR_COUNT_SQL} AS error_calls, {blocked} AS blocked_calls"
    queries = {"models": f"""
        SELECT model_id, provider, {counts}, {tokens}, {errors}, {latency}
        FROM llm_calls WHERE {where}
        GROUP BY model_id, provider ORDER BY cost_usd DESC"""}
    if not models_only:
        queries["daily"] = f"""
            SELECT {day} AS day, {counts}, {tokens}, {errors}
            FROM llm_calls WHERE {where}
            GROUP BY day ORDER BY day"""
        queries["agents"] = f"""
            SELECT COALESCE(agent_name, '(unattributed)') AS agent_name, {counts},
                   COUNT(DISTINCT session_id) AS session_count, {errors}, {latency}
            FROM llm_calls WHERE {where}
            GROUP BY COALESCE(agent_name, '(unattributed)') ORDER BY cost_usd DESC"""
        queries["teams"] = f"""
            SELECT team, {counts}, COUNT(DISTINCT session_id) AS session_count,
                   {_ERROR_COUNT_SQL} AS error_count, {blocked} AS blocked_count
            FROM llm_calls WHERE {where} AND team IS NOT NULL
            GROUP BY team ORDER BY cost_usd DESC"""
    return queries


def _report_row(row: dict) -> dict:
    if "latency" in row:
        values = row.pop("latency")
        if isinstance(values, str):
            values = json.loads(values)
        for i, p in enumerate((50, 95, 99)):
            row[f"p{p}_latency_ms"] = round(float(values[i]), 1) if values else None
    return row


def _flagged_row(d: dict) -> dict:
    if d.get("timestamp") is not None:
        d["timestamp"] = _to_iso(d["timestamp"])
    if isinstance(d.get("tool_calls"), str):
        with contextlib.suppress(Exception):
            d["tool_calls"] = json.loads(d["tool_calls"])
    return d


def _to_iso(v) -> str:
    """A timestamp in any of the shapes the two backends produce: unix
    number (SQLite), datetime (raw asyncpg), or already an ISO string
    (anything that went through _pg_plain)."""
    if isinstance(v, (int, float)):
        return _unix_to_iso(v)
    if isinstance(v, str):
        return v
    return v.isoformat()


def _iteration_row(d: dict) -> dict:
    d["started_at"] = _to_iso(d["started_at"])
    d["last_call_at"] = _to_iso(d["last_call_at"])
    if d.get("cost_usd") is not None:
        d["cost_usd"] = float(d["cost_usd"])
    return d


# A key with the person it belongs to, when it belongs to one.
_OWNED_TOKEN = """SELECT t.*, p.email AS person_email, p.name AS person_name, p.removed_at AS person_removed_at,
        p.groups AS person_groups
    FROM api_tokens t LEFT JOIN people p ON p.id = t.person_id """


def _leaving(now: float, *, pg: bool) -> dict[str, str]:
    """What ends when a person leaves. One transaction, so there is no moment with half of it done."""
    who, at = "$1" if pg else "?1", repr(float(now))
    return {
        "removed": f"UPDATE people SET removed_at = {at} WHERE id = {who} AND removed_at IS NULL",
        "signins_ended": f"UPDATE signins SET revoked_at = {at} WHERE person_id = {who} AND revoked_at IS NULL",
        "keys_ended": f"UPDATE api_tokens SET revoked_at = {at} WHERE person_id = {who} AND revoked_at IS NULL",
    }


def _listed_token(row: dict[str, Any]) -> dict[str, Any]:
    """A key as lists show it: never its hash."""
    row.pop("token_hash", None)
    row.pop("person_groups", None)
    return row


def _signin_scope(row: dict[str, Any]) -> dict[str, Any]:
    """The projects column back to a list (None stays None: unscoped)."""
    raw = row.get("projects")
    if isinstance(raw, str):
        try:
            row["projects"] = json.loads(raw)
        except ValueError:
            row["projects"] = []
    return row


def _person_row(row: dict[str, Any]) -> dict[str, Any]:
    """Groups and projects back to lists, timestamps to ISO, for the API."""
    _signin_scope(row)
    raw = row.get("groups")
    if isinstance(raw, str):
        try:
            row["groups"] = json.loads(raw)
        except ValueError:
            row["groups"] = []
    for col in ("created_at", "last_login_at", "removed_at"):
        val = row.get(col)
        if isinstance(val, (int, float)):
            row[col] = datetime.datetime.fromtimestamp(val, tz=datetime.timezone.utc).isoformat()
    return row


def _notification_row(row: dict[str, Any]) -> dict[str, Any]:
    """Timestamps as ISO strings for the API; the table keeps epoch floats."""
    for col in ("timestamp", "delivered_at"):
        val = row.get(col)
        if isinstance(val, (int, float)):
            row[col] = datetime.datetime.fromtimestamp(
                val, tz=datetime.timezone.utc).isoformat()
    return row


def _policy_columns(policy: Optional[dict]) -> tuple[Optional[str], ...]:
    """A team card's four lists as the column values the INSERT expects:
    comma-joined pattern strings, None for a list the card does not set."""
    policy = policy or {}
    out: list[Optional[str]] = []
    for field in ("allow_models", "deny_models", "allow_providers", "deny_providers"):
        value = policy.get(field)
        if isinstance(value, (list, tuple)):
            value = ",".join(str(v).strip() for v in value if str(v).strip())
        out.append(value or None)
    return tuple(out)


# A batch owns no extra copies of prompts, tool arguments or responses.
# Removing a call also removes its report entry (including during retention).
_REPLAY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS replay_steps (
        job_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        ref_id TEXT NOT NULL,
        model TEXT NOT NULL,
        provider TEXT NOT NULL,
        replay_session_id TEXT NOT NULL,
        started_at DOUBLE PRECISION NOT NULL,
        position_in_job INTEGER NOT NULL,
        initial_total INTEGER,
        dataset_version INTEGER,
        comparison_id TEXT,
        original_action_id TEXT NOT NULL REFERENCES llm_calls(action_id) ON DELETE CASCADE,
        replay_action_id TEXT REFERENCES llm_calls(action_id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'pending',
        PRIMARY KEY (job_id, position_in_job)
    )""",
    "CREATE INDEX IF NOT EXISTS replay_source_idx ON replay_steps (scope, ref_id)",
    "CREATE INDEX IF NOT EXISTS replay_session_idx ON replay_steps (replay_session_id)",
    "CREATE INDEX IF NOT EXISTS replay_original_idx ON replay_steps (original_action_id)",
    "CREATE INDEX IF NOT EXISTS replay_result_idx ON replay_steps (replay_action_id)",
)
_REPLAY_FIELDS = ("job_id", "scope", "ref_id", "model", "provider", "replay_session_id", "started_at",
                  "dataset_version", "comparison_id")
_REPLAY_INSERT = ("INSERT INTO replay_steps (" + ", ".join(_REPLAY_FIELDS) +
                  ", position_in_job, original_action_id, initial_total) VALUES ")
_REPLAY_DETAIL = ("SELECT original_action_id, replay_action_id, status FROM replay_steps "
                  "WHERE job_id = ")


def _replay_rows(job, calls):
    header = tuple(job.get(k) if k in ("dataset_version", "comparison_id") else job[k] for k in _REPLAY_FIELDS)
    return [(*header, i, call["action_id"], len(calls)) for i, call in enumerate(calls)]


def _replay_list(filters, *, pg):
    fields = ", ".join(_REPLAY_FIELDS)
    sql = f"SELECT {fields}, COUNT(*) AS total, MAX(initial_total) AS initial_total FROM replay_steps"
    params, clauses = [], []
    for name in ("job_id", "scope", "ref_id", "replay_session_id", "dataset_version"):
        if filters.get(name):
            params.append(filters[name])
            clauses.append(name + " = " + (f"${len(params)}" if pg else "?"))
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return sql + f" GROUP BY {fields} ORDER BY started_at", params


def _history_page(rows, request: History, *, pg: bool):
    # The LEFT JOIN on totals guarantees a metadata row even on an empty page.
    total = rows[0]["_total"]
    agents = json.loads(rows[0]["_agents"] or "[]") if request.agents else []
    items, cursor = [], None
    for raw in rows[:request.limit]:
        if raw["_ts"] is None:
            break
        row = _pg_plain(raw) if pg else dict(raw)
        if not pg:
            row = _sqlite_session_row(row) if not row.get("_events") else row
        if row.get("_events"):
            data = _event_only_session_row({
                "session_id": row["_ref"], "started_at": row["_start"],
                "last_call_at": row["_ts"], "event_count": row["_events"],
                "source": row.get("_source"),
            })
            if "_agent" in row:
                data["agent_name"] = row["_agent"]
            elif row.get("_source") == "gateway":
                data["agent_name"] = row.get("_gateway_agent")
            if row.get("_source") == "gateway":
                data["source"] = "gateway"  # the count is of tool calls, not hook events
            row.update(data)
        row["pinned"] = bool(row["pinned"])
        row["project_auto"] = row["_own"] is None and bool(row["project"])
        row.pop("promise_seen", None)
        items.append({k: v for k, v in row.items() if not k.startswith("_")})
    if len(rows) > request.limit:
        last = items[-1]
        pos = request.cursor.position if request.cursor else request.offset
        cursor = Cursor(rows[request.limit - 1]["_ts"], last[request.kind + "_id"], pos + len(items))
    return items, total, cursor, agents


class Store(ABC):
    """Common interface — use Store.connect(), not the subclasses directly."""

    @classmethod
    async def connect(cls, dsn: str, *, leader=None) -> "Store":
        if dsn.startswith("sqlite"):
            return await _SqliteStore._connect(dsn)
        return await _PostgresStore._connect(dsn, leader=leader)

    @abstractmethod
    async def save(
        self,
        action_id: str,
        req: CanonicalRequest,
        resp: CanonicalResponse,
        *,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_name: Optional[str] = None,
        app_id: Optional[str] = None,
        parent_action_id: Optional[str] = None,
        environment: str = "development",
        handoff_from: Optional[str] = None,
        handoff_to: Optional[str] = None,
        status_code: int = 200,
        error_detail: Optional[str] = None,
        framework: Optional[str] = None,
        thread_id: Optional[str] = None,
        step_index: Optional[int] = None,
        turn_index: Optional[int] = None,
        prev_action_id: Optional[str] = None,
        run_id: Optional[str] = None,
        iteration: Optional[int] = None,
        loop_flags: Optional[str] = None,
        team: Optional[str] = None,
        budget_estimate_usd: Optional[float] = None,
        person_id: Optional[str] = None,
        user_label: Optional[str] = None,
    ) -> None: ...

    @abstractmethod
    async def history(self, request: History):
        """A bounded page, total visible matches, continuation and palette agents."""

    @abstractmethod
    async def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        """Aggregate calls by run_id, newest first. An inferred run
        (auto-run-*) is hidden until a second iteration confirms a loop or
        it reaches five calls, which is a job worth seeing even untagged;
        stray single calls never become a loop on their own."""
        ...

    @abstractmethod
    async def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        """Aggregate one run, including promise_seen (completion-promise flag
        observed on any call). None when the run has no calls."""
        ...

    @abstractmethod
    async def get_run_iterations(self, run_id: str) -> list[dict[str, Any]]:
        """Per-iteration aggregates for one run, in iteration order."""
        ...

    @abstractmethod
    async def get_flagged_calls(self, run_id: str) -> list[dict[str, Any]]:
        """Calls in a run that carry loop_flags, oldest first — the drill-down
        behind the Loop Lens flagged-calls count."""
        ...

    @abstractmethod
    async def save_tool_executions(self, executions: list[dict[str, Any]]) -> None:
        """Persist derived tool-execution records (paired tool call → result)."""
        ...

    @abstractmethod
    async def get_tool_executions(self, session_id: str) -> list[dict[str, Any]]:
        """Tool executions for a session, in execution order."""
        ...

    @abstractmethod
    async def save_gateway_call(self, row: dict[str, Any]) -> None:
        """Record one call through the tool gateway, before it goes out."""
        ...

    @abstractmethod
    async def finish_gateway_call(self, call_id: str, *, outcome: str, reason: Optional[str],
                                  result: Any, latency_ms: float, truncated: bool) -> int:
        """Close a recorded call. Never recreates a row that was erased meanwhile."""
        ...

    @abstractmethod
    async def get_gateway_calls(self, session_id: str) -> list[dict[str, Any]]:
        """Gateway tool calls for a session, oldest first."""
        ...

    @abstractmethod
    async def search_gateway_calls(self, query: str, limit: int = 50, *,
                                   before: Optional[tuple[float, str]] = None) -> list[dict[str, Any]]:
        """Newest gateway tool calls whose tool, server, agent, arguments or
        result contain the text. `before` is (unix seconds, id) of the last row seen."""
        ...

    @abstractmethod
    async def save_agent_events(self, events: list[dict[str, Any]]) -> None:
        """Persist agent events (hook, telemetry or transcript records of
        what the agent did on its machine: tools run, permissions asked or
        denied, sub-agents, compaction, session lifecycle)."""
        ...

    @abstractmethod
    async def get_agent_events(self, session_id: str, limit: int = 2000) -> list[dict[str, Any]]:
        """Agent events for a session (and its sub-agents), oldest first."""
        ...

    @abstractmethod
    async def count_agent_events(self, session_ids: list[str]) -> dict[str, int]:
        """Agent event counts per session id."""
        ...

    @abstractmethod
    async def reprice_unpriced(self, price) -> int:
        """Give a cost to every call recorded without one, using ``price``
        (model_id, tokens_in, tokens_out, cache_read, cache_write, provider)
        -> cost or None. Calls that still have no price stay as they are.
        Returns how many calls were priced."""
        ...

    @abstractmethod
    async def get(self, action_id: str) -> Optional[dict[str, Any]]: ...

    @abstractmethod
    async def get_session(self, session_id: str) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def list_event_only_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        """Sessions the agent's own record knows (hooks, telemetry,
        transcript) but the proxy never saw a model call for: the shape
        behind a managed gateway. Same row shape as list_sessions, with
        call_count 0 and an event_count."""

    @abstractmethod
    async def search(self, query: str, limit: int = 50, *,
                     filters: Optional[dict[str, str]] = None,
                     projects: Optional[frozenset[str]] = None) -> list[dict[str, Any]]:
        """Apply any scope and field predicate before limiting full-text hits."""

    @abstractmethod
    async def get_session_cost(self, session_id: str) -> float: ...

    @abstractmethod
    async def get_agent_cost(self, agent_name: str, since_ts: float) -> float: ...

    @abstractmethod
    async def get_user_cost(self, user_id: str, since_ts: float) -> float: ...

    @abstractmethod
    async def get_team_cost(self, team: str, since_ts: float) -> float: ...

    @abstractmethod
    async def get_team_costs(self, teams: list[str], since_ts: float) -> dict[str, float]:
        """Today's billable costs for the report's budgeted teams, in one query."""

    @abstractmethod
    async def get_team_budgets(self) -> dict[str, float]:
        """team name → daily allowance, from live (unrevoked) team cards that
        carry one. A team with several cards gets the strictest (smallest)."""
        ...

    @abstractmethod
    async def get_token_rows(self, scope: str, value: str) -> list[dict[str, Any]]:
        """Token/cost columns for every call in a scope — scope is one of
        'session_id', 'run_id', 'action_id'. Input to cost what-if."""
        ...

    @abstractmethod
    async def hidden_groups(self, kind: str, refs: list[str], projects) -> set[str]:
        """Subset of the requested groups with at least one out-of-scope call."""

    @abstractmethod
    def iter_report_sessions(self, since_ts: float, *, totals: bool,
                             session_ids: Optional[list[str]] = None, projects=None) -> AsyncIterator[dict]:
        """Windowed filing keys, optionally with call, spend and error totals."""

    async def get_session_totals(self, since_ts: float) -> list[dict[str, Any]]:
        return [row async for row in self.iter_report_sessions(since_ts, totals=True)]

    @abstractmethod
    async def get_run_calls(self, run_id: str) -> list[dict[str, Any]]:
        """Every call in a run, oldest first — the batch-replay work list."""
        ...

    async def start_replay(self, job: dict, calls: list[dict]) -> None:
        await self.start_replays([job], calls)

    @abstractmethod
    async def start_replays(self, jobs: list[dict], calls: list[dict]) -> None: ...

    @abstractmethod
    async def record_replay(self, job_id: str, position: int, step: dict) -> None: ...

    @abstractmethod
    async def list_replays(self, **filters: str) -> list[dict]: ...

    @abstractmethod
    async def replay_steps(self, job_id: str) -> list[dict]: ...

    @abstractmethod
    async def set_label(self, scope: str, ref_id: str,
                        name: Optional[str] = None,
                        pinned: Optional[bool] = None,
                        project: Optional[str] = None,
                        budget_usd: Optional[float] = None,
                        icon: Optional[str] = None,
                        color: Optional[str] = None) -> dict[str, Any]:
        """Upsert a human label for a session or run — only the provided
        fields change; empty string clears a text field, 0 clears the
        budget ceiling. icon and color are the picker's marks, validated
        at the endpoint against marks.py. Returns the row."""
        ...

    @abstractmethod
    async def get_labels(self, scope: str) -> dict[str, dict[str, Any]]:
        """ref_id → {name, pinned, project, budget_usd, icon, color,
        updated_at} for one scope."""
        ...

    @abstractmethod
    async def delete_label(self, scope: str, ref_id: str) -> int:
        """Remove one marker row; returns rows deleted (0 or 1)."""
        ...

    @abstractmethod
    async def get_unattributed_calls(
        self, limit: int = 500,
        after: Optional[tuple[float, str]] = None,
    ) -> list[dict[str, Any]]:
        """Calls missing framework or agent_name, oldest first, strictly
        after the (timestamp, action_id) cursor: the raw material for
        re-running detection. Cursor pagination (not offset, not
        first-page-forever) so a sweep visits every gap row exactly once
        even when thousands of them are undetectable."""
        ...

    @abstractmethod
    async def update_attribution(self, action_id: str,
                                 framework: Optional[str],
                                 agent_name: Optional[str]) -> None:
        """Fill attribution gaps on one call. Only NULL columns are
        written: values set at capture time are never overwritten."""
        ...

    @abstractmethod
    async def list_projects(self) -> list[str]:
        """Distinct project names — filed-under names plus declared
        (possibly still empty) projects, alphabetical."""
        ...

    @abstractmethod
    async def project_assignments(self) -> dict[str, dict[str, str]]:
        """Only explicit session and run projects, without other label metadata."""

    @abstractmethod
    async def get_project_rules(self) -> dict[str, str]:
        """app_id → project for declared projects bound to an app."""
        ...

    @abstractmethod
    async def rename_project(self, old: str, new: str) -> int:
        """Rename everywhere: filed labels, the marker row, its binding.
        Returns how many filed rows moved."""
        ...

    @abstractmethod
    async def unfile_project(self, name: str) -> int:
        """Remove the project as a concept: delete its marker (and binding)
        and unfile everything labeled under it. Captured data survives.
        Returns how many rows were unfiled."""
        ...

    @abstractmethod
    async def mark_run_ended(self, run_id: str, ended_at: float) -> None:
        """Record that a runner explicitly finished this run (idempotent)."""
        ...

    @abstractmethod
    async def get_run_signatures(self, min_last_seen: float) -> list[dict[str, Any]]:
        """Persisted loop signatures seen since `min_last_seen` — loaded at
        boot so inferred-run identity (and the walls hung on it) survives a
        proxy restart (#100)."""
        ...

    @abstractmethod
    async def upsert_run_signature(self, app_key: str, digest: str, run_id: str,
                                   iteration: Optional[int], last_seen: float) -> None:
        """Write-through for one loop signature: claim, refresh, or advance."""
        ...

    @abstractmethod
    async def get_run_recent_cost(self, run_id: str, since_ts: float) -> float:
        """The run's spend since `since_ts` — the burn-rate numerator."""
        ...

    @abstractmethod
    async def get_run_end_markers(self, run_ids: list[str]) -> dict[str, float]:
        """run_id -> ended_at for those of run_ids carrying an explicit ended
        marker. The timestamp matters: a marker only holds until the run
        speaks again."""
        ...

    @abstractmethod
    async def get_period_cost(self, since_ts: float) -> float: ...

    @abstractmethod
    async def get_estimated_cost(self, since_ts: float, kind: Optional[str] = None,
                                 ref: Optional[str] = None) -> float:
        """The part of spend since `since_ts` that is an estimate (calls whose
        provider reported no usage). `kind` narrows it to one session, agent,
        user, team or run; None covers the whole ledger."""
        ...

    @abstractmethod
    async def get_report_aggregates(self, since_ts: float,
                                    tz_offset_minutes: int = 0,
                                    session_ids: Optional[list[str]] = None, *,
                                    models_only: bool = False) -> dict[str, list[dict[str, Any]]]:
        """Raw per-day / per-model / per-agent aggregates for calls at or
        after since_ts — the input to reports.build_report(). Days are
        'YYYY-MM-DD' strings bucketed at UTC + tz_offset_minutes.
        CSV exports set models_only to skip all other breakdowns."""
        ...

    @abstractmethod
    async def session_filing_keys(self) -> list[dict[str, Any]]:
        """Session, app and run IDs for complete project membership resolution."""

    @abstractmethod
    async def _delete_records(self, target: str | list[str], *, user: bool) -> dict[str, int]:
        """Erase a user's calls or the supplied sessions atomically."""

    async def delete_sessions(self, session_ids: list[str]) -> dict[str, int]:
        return await self._delete_records(session_ids, user=False)

    async def delete_session(self, session_id: str) -> int:
        """Delete a session's records and return its call count."""
        return (await self.delete_sessions([session_id]))["calls_deleted"]

    @abstractmethod
    async def ping(self) -> None:
        """Raise if the backend is not reachable. Used by the readiness probe."""
        ...

    # ── API tokens (timestamps are unix seconds) ─────────────────────────────

    @abstractmethod
    async def create_token(
        self, token_id: str, name: str, token_hash: str, role: str,
        created_at: float, expires_at: Optional[float],
        budget_daily: Optional[float] = None,
        policy: Optional[dict[str, Optional[str]]] = None,
        entitlements: Optional[str] = None,
    ) -> None:
        """``policy`` holds a team card's own allow and deny lists
        (allow_models, deny_models, allow_providers, deny_providers) as
        comma-separated pattern strings, or None for a card without.
        ``entitlements`` is the JSON text of the roles and attributes an
        agent credential carries. It is fixed when the credential is made."""
        ...

    @abstractmethod
    async def get_token_by_hash(self, token_hash: str) -> Optional[dict[str, Any]]:
        """Return the token row for a hash, or None. Includes revoked_at/expires_at."""
        ...

    @abstractmethod
    async def list_tokens(self) -> list[dict[str, Any]]:
        """List tokens (metadata only — never the hash), newest first."""
        ...

    @abstractmethod
    async def revoke_token(self, token_id: str, revoked_at: float) -> int:
        """Mark a token revoked. Returns the number of rows updated (0 if unknown)."""
        ...

    @abstractmethod
    async def purge_older_than(self, cutoff_ts: float) -> int:
        """Delete calls older than cutoff_ts (unix seconds). Returns rows deleted."""
        ...

    async def delete_user_records(self, user_id: str) -> dict[str, int]:
        return await self._delete_records(user_id, user=True)

    async def delete_user(self, user_id: str) -> int:
        """Erase the user's calls and linked tools. Return the call count."""
        return (await self.delete_user_records(user_id))["calls_deleted"]

    # ── Audit log ────────────────────────────────────────────────────────────

    # ── Audit log: an append-only, hash-chained record ──────────────────────
    # The chain state (lock and key) is created lazily so both backends share
    # it without touching their constructors; create_app sets audit_hmac_key
    # after connect. The database serializes chain heads across workers.

    def _chain_lock(self) -> asyncio.Lock:
        if not hasattr(self, "_audit_lock"):
            self._audit_lock = asyncio.Lock()
        if not hasattr(self, "audit_hmac_key"):
            self.audit_hmac_key = None
        return self._audit_lock

    # ── people and sign-ins (0.16 identity) ──────────────────────────────
    @abstractmethod
    async def upsert_person(self, issuer: str, subject: str, *, email: Optional[str],
                            name: Optional[str], role: str, groups: list[str],
                            projects: Optional[list[str]], now: float) -> dict[str, Any]:
        """The person behind an identity-provider subject, created on first
        sign-in and refreshed on every later one (role and groups follow the
        provider). Returns the row."""
        ...

    @abstractmethod
    async def get_person(self, person_id: str) -> Optional[dict[str, Any]]: ...

    @abstractmethod
    async def list_people(self) -> list[dict[str, Any]]:
        """Everyone who has signed in, newest sign-in first."""
        ...

    @abstractmethod
    async def create_signin(self, signin_id: str, person_id: str, *, now: float,
                            expires_at: float, client: Optional[str]) -> None: ...

    @abstractmethod
    async def get_signin(self, signin_id: str) -> Optional[dict[str, Any]]:
        """The sign-in row joined with its person (role, email, name), or
        None when unknown or revoked."""
        ...

    @abstractmethod
    async def touch_signin(self, signin_id: str, now: float) -> None: ...

    @abstractmethod
    async def revoke_signin(self, signin_id: str, now: float) -> int: ...

    async def find_person(self, issuer: str, subject: str) -> Optional[dict[str, Any]]:
        found = await self._dataset_read("SELECT id FROM people WHERE issuer=? AND subject=?", [issuer, subject])
        return await self.get_person(found[0]["id"]) if found else None

    async def set_access(self, person_id: str, role: str, projects: Optional[list[str]]) -> int:
        """What an invited person may do. A company sign-in's groups set it at every sign-in instead."""
        return await self._change("UPDATE people SET role=?, projects=? WHERE id=?",
                                  [role, json.dumps(projects) if projects is not None else None, person_id])

    async def add_invite(self, row: dict[str, Any]) -> None:
        names = list(row)
        await self._change(f"INSERT INTO invites ({', '.join(names)}) VALUES ({','.join('?' * len(names))})",
                           [row[n] for n in names])

    async def get_invite(self, token_hash: str) -> Optional[dict[str, Any]]:
        found = await self._dataset_read("SELECT * FROM invites WHERE token_hash=?", [token_hash])
        return found[0] if found else None

    async def list_invites(self) -> list[dict[str, Any]]:
        return await self._dataset_read("SELECT * FROM invites ORDER BY created_at DESC LIMIT 200", [])

    async def use_invite(self, invite_id: str, now: float) -> int:
        """1 for the one caller who gets it, 0 for everyone after."""
        return await self._change("UPDATE invites SET accepted_at=? WHERE id=? AND accepted_at IS NULL "
                                  "AND revoked_at IS NULL AND expires_at>?", [now, invite_id, now])

    async def end_invite(self, invite_id: str, now: float) -> int:
        return await self._change("UPDATE invites SET revoked_at=? WHERE id=? AND accepted_at IS NULL "
                                  "AND revoked_at IS NULL", [now, invite_id])

    @abstractmethod
    async def remove_person(self, person_id: str, now: float) -> dict[str, int]:
        """The person leaves: their sign-ins and every key they own end in one
        step, and they cannot sign in until they are let back in."""
        ...

    @abstractmethod
    async def restore_person(self, person_id: str) -> int:
        """Let a removed person sign in again. Their old keys stay ended."""
        ...

    @abstractmethod
    async def revoke_signins_for(self, person_id: str, now: float) -> int:
        """Sign a person out everywhere. Returns how many sign-ins ended."""
        ...

    @abstractmethod
    async def add_notification(self, row: dict[str, Any]) -> None:
        """Record a notification the moment it is queued (status pending)."""
        ...

    @abstractmethod
    async def update_notification(self, notification_id: str, *, status: str,
                                  attempts: int, delivered_at: Optional[float],
                                  error: Optional[str]) -> None:
        """The delivery outcome: delivered or failed, after how many tries."""
        ...

    @abstractmethod
    async def list_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        """Recent notifications, newest first: the dashboard's delivery history."""
        ...

    @abstractmethod
    async def notified_targets(self, types: tuple[str, ...]) -> set[str]:
        """Target ids that already received a notification of any of these
        types, so a restart does not re-announce every ended run."""
        ...

    async def add_audit(self, entry: dict[str, Any], *, change=None) -> dict[str, Any]:
        """Append an audit entry and any approval transition as one transaction."""
        async with self._chain_lock():
            return await self.append_audit(entry, change)

    async def governance_queue(self, now):
        return await self._dataset_read(
            """SELECT id,summary,created,expires,status,reviewer,reason FROM governance_approvals
               WHERE expires>? ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END,created LIMIT 500""", [now])

    async def audit_summary(self, since, until):
        return await self._dataset_read(
            """SELECT action,actor_role,COUNT(*) AS events FROM audit_log
               WHERE timestamp>=? AND timestamp<? GROUP BY action,actor_role ORDER BY events DESC,action,actor_role""",
            [since, until])

    @abstractmethod
    async def list_audit(self, limit: int = 100, *, action: Optional[str] = None,
                         actor: Optional[str] = None, target: Optional[str] = None,
                         since: Optional[float] = None, until: Optional[float] = None,
                         before_seq: Optional[int] = None) -> list[dict[str, Any]]:
        """Recent audit entries, newest first, optionally filtered; page with
        before_seq (the smallest seq already seen)."""
        ...

    @abstractmethod
    async def audit_rows_ascending(self) -> list[dict[str, Any]]:
        """Every chained row (seq not null), raw timestamps, ascending seq."""
        ...

    @abstractmethod
    async def count_pre_chain_audit(self) -> int:
        """Rows written before the chain existed (no seq)."""
        ...

    async def verify_audit_chain(self) -> dict[str, Any]:
        from .auditchain import verify
        self._chain_lock()
        rows = await self.audit_rows_ascending()
        pre = await self.count_pre_chain_audit()
        return verify(rows, self.audit_hmac_key, pre_chain=pre)

    @abstractmethod
    async def close(self) -> None: ...


# ── SQLite ───────────────────────────────────────────────────────────────────

class _SqliteStore(governance_store.SQLiteGovernance, dataset_store.SQLiteDatasets, Store):

    def __init__(self, db) -> None:
        self._db = db

    @classmethod
    async def _connect(cls, dsn: str) -> "_SqliteStore":
        import aiosqlite
        path = dsn.split("sqlite:///", 1)[1] or ":memory:"
        db = await aiosqlite.connect(path, factory=_sqlite_connection)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS llm_calls (
                action_id   TEXT PRIMARY KEY,
                session_id  TEXT,
                timestamp   REAL NOT NULL,
                model_id    TEXT NOT NULL,
                provider    TEXT NOT NULL,
                messages    TEXT NOT NULL,
                tools       TEXT,
                content     TEXT,
                tool_calls  TEXT,
                stop_reason TEXT,
                tokens_in   INTEGER,
                tokens_out  INTEGER,
                latency_ms  INTEGER
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS llm_calls_ts_idx
            ON llm_calls (timestamp)
        """)
        for col, col_type in _MIGRATION_COLUMNS:
            # Column already exists on an upgraded DB — that's fine, skip it.
            with contextlib.suppress(Exception):
                await db.execute(f"ALTER TABLE llm_calls ADD COLUMN {col} {col_type}")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_tokens (
                token_id   TEXT PRIMARY KEY,
                name       TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                role       TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL,
                budget_daily REAL,
                revoked_at REAL,
                allow_models TEXT,
                deny_models TEXT,
                allow_providers TEXT,
                deny_providers TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id           TEXT PRIMARY KEY,
                timestamp    REAL NOT NULL,
                actor_role   TEXT,
                actor_source TEXT,
                actor        TEXT,
                action       TEXT NOT NULL,
                target       TEXT,
                details      TEXT,
                client       TEXT
            )
        """)
        # 0.15 notifications: every webhook the ledger sends, and whether
        # it landed. The dashboard's delivery history reads this.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id           TEXT PRIMARY KEY,
                timestamp    REAL NOT NULL,
                type         TEXT NOT NULL,
                target_kind  TEXT,
                target_id    TEXT,
                summary      TEXT,
                format       TEXT,
                status       TEXT NOT NULL,
                attempts     INTEGER DEFAULT 0,
                delivered_at REAL,
                error        TEXT,
                key          TEXT
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_ts ON notifications(timestamp)")
        # 0.16 identity: the people an identity provider vouched for, and
        # their sign-ins (server-side sessions the cookie points at).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS people (
                id            TEXT PRIMARY KEY,
                issuer        TEXT NOT NULL,
                subject       TEXT NOT NULL,
                email         TEXT,
                name          TEXT,
                role          TEXT NOT NULL,
                groups        TEXT,
                projects      TEXT,
                created_at    REAL NOT NULL,
                last_login_at REAL NOT NULL,
                UNIQUE (issuer, subject)
            )
        """)
        with contextlib.suppress(Exception):
            await db.execute("ALTER TABLE people ADD COLUMN projects TEXT")
        with contextlib.suppress(Exception):
            await db.execute("ALTER TABLE people ADD COLUMN removed_at REAL")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS signins (
                id           TEXT PRIMARY KEY,
                person_id    TEXT NOT NULL,
                created_at   REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                expires_at   REAL NOT NULL,
                client       TEXT,
                revoked_at   REAL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS invites (
                id          TEXT PRIMARY KEY,
                token_hash  TEXT NOT NULL UNIQUE,
                who         TEXT,
                role        TEXT NOT NULL,
                projects    TEXT,
                person_id   TEXT,
                created_by  TEXT,
                created_at  REAL NOT NULL,
                expires_at  REAL NOT NULL,
                accepted_at REAL,
                revoked_at  REAL
            )
        """)
        for col, col_type in (("seq", "INTEGER"), ("prev_hash", "TEXT"), ("row_hash", "TEXT")):
            # The hash chain's columns; already present on an upgraded DB.
            with contextlib.suppress(Exception):
                await db.execute(f"ALTER TABLE audit_log ADD COLUMN {col} {col_type}")
        await db.execute("CREATE INDEX IF NOT EXISTS audit_log_seq ON audit_log(seq)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tool_executions (
                tool_call_id          TEXT,
                tool_name             TEXT,
                arguments             TEXT,
                issued_by_action_id   TEXT,
                resolved_by_action_id TEXT,
                session_id            TEXT,
                thread_id             TEXT,
                latency_ms            INTEGER,
                is_error              INTEGER,
                timestamp             REAL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS tool_executions_session_idx
            ON tool_executions (session_id) WHERE session_id IS NOT NULL
        """)
        await db.execute(_GATEWAY_CALL_TABLE.format(real="REAL"))
        for index in _GATEWAY_CALL_INDEXES:
            await db.execute(index)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS agent_events (
                id            TEXT PRIMARY KEY,
                session_id    TEXT NOT NULL,
                agent_id      TEXT,
                agent_type    TEXT,
                event         TEXT NOT NULL,
                outcome       TEXT,
                tool_name     TEXT,
                tool_use_id   TEXT,
                tool_input    TEXT,
                tool_response TEXT,
                reason        TEXT,
                duration_ms   INTEGER,
                prompt_id     TEXT,
                cwd           TEXT,
                source        TEXT NOT NULL,
                detail        TEXT,
                timestamp     REAL NOT NULL,
                parent_id     TEXT
            )
        """)
        with contextlib.suppress(Exception):   # upgraded DBs: the column arrives later
            await db.execute("ALTER TABLE agent_events ADD COLUMN parent_id TEXT")
        with contextlib.suppress(Exception):
            await db.execute("ALTER TABLE agent_events ADD COLUMN person_id TEXT")
        await db.execute("""
            CREATE INDEX IF NOT EXISTS agent_events_session_idx
            ON agent_events (session_id, timestamp)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS run_markers (
                run_id   TEXT PRIMARY KEY,
                ended_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS run_signatures (
                app_key   TEXT NOT NULL,      -- app id or framework ('-' if none)
                digest    TEXT NOT NULL,      -- stable system-prompt digest
                run_id    TEXT NOT NULL,
                iteration INTEGER,
                last_seen REAL NOT NULL,
                PRIMARY KEY (app_key, digest)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS labels (
                scope      TEXT NOT NULL,      -- 'session' | 'run'
                ref_id     TEXT NOT NULL,
                name       TEXT,               -- human label ("overnight auth fix")
                pinned     INTEGER DEFAULT 0,
                project    TEXT,
                icon       TEXT,               -- picker mark, a marks.LABEL_ICONS name
                color      TEXT,               -- picker mark, a marks.LABEL_COLORS name
                updated_at REAL NOT NULL,
                PRIMARY KEY (scope, ref_id)
            )
        """)
        with contextlib.suppress(Exception):
            await db.execute("ALTER TABLE api_tokens ADD COLUMN budget_daily REAL")
        # 0.15 fleet refusal controls: a team card's own allow and deny lists.
        # entitlements: the roles and attributes an agent credential carries.
        for col in ("allow_models", "deny_models", "allow_providers", "deny_providers", "entitlements", "person_id"):
            with contextlib.suppress(Exception):
                await db.execute(f"ALTER TABLE api_tokens ADD COLUMN {col} TEXT")
        # The kept tool server session a gateway call used, on a table made before sessions.
        with contextlib.suppress(Exception):
            await db.execute("ALTER TABLE gateway_tool_calls ADD COLUMN tool_session TEXT")
        for col in ("person_id", "user_label"):
            with contextlib.suppress(Exception):
                await db.execute(f"ALTER TABLE gateway_tool_calls ADD COLUMN {col} TEXT")
        # 0.11 spend meter: a run's cost ceiling rides its label row.
        with contextlib.suppress(Exception):
            await db.execute("ALTER TABLE labels ADD COLUMN budget_usd REAL")
        # Icon and color marks ride the label row too.
        for col in ("icon", "color"):
            with contextlib.suppress(Exception):
                await db.execute(f"ALTER TABLE labels ADD COLUMN {col} TEXT")
        for statement in _HISTORY_INDEXES:
            await db.execute(statement)
        for statement in _REPLAY_SCHEMA + dataset_store.SCHEMA + governance_store.SCHEMA + inbox.SCHEMA + agent_checks.SCHEMA + platform_admin.SCHEMA:
            await db.execute(statement)
        async with db.execute("PRAGMA table_info(eval_versions)") as cur:
            upgrade_thresholds = "thresholds" not in {r[1] for r in await cur.fetchall()}
        if upgrade_thresholds:
            await db.execute("ALTER TABLE eval_versions ADD COLUMN thresholds TEXT NOT NULL DEFAULT '{}'")
        async with db.execute("PRAGMA table_info(replay_steps)") as cur:
            replay_columns = {r[1] for r in await cur.fetchall()}
        if "comparison_id" not in replay_columns:
            await db.execute("ALTER TABLE replay_steps ADD COLUMN comparison_id TEXT")
        for col in ("initial_total", "dataset_version"):
            if col not in replay_columns:
                await db.execute(f"ALTER TABLE replay_steps ADD COLUMN {col} INTEGER")
        await db.commit()
        return cls(db)

    async def save(self, action_id, req, resp, *, session_id=None, user_id=None,
                   agent_name=None, app_id=None, parent_action_id=None,
                   environment="development", handoff_from=None, handoff_to=None,
                   status_code=200, error_detail=None, framework=None,
                   thread_id=None, step_index=None, turn_index=None,
                   prev_action_id=None, run_id=None, iteration=None,
                   loop_flags=None, team=None, billing=None, budget_estimate_usd=None,
                   person_id=None, user_label=None) -> None:
        args = (
            """
            INSERT INTO llm_calls
                (action_id, session_id, timestamp, model_id, provider,
                 messages, tools, content, tool_calls, stop_reason,
                 tokens_in, tokens_out, latency_ms,
                 user_id, agent_name, app_id, parent_action_id, environment,
                 system_prompt, temperature, max_tokens,
                 tool_results, cost_usd, handoff_from, handoff_to,
                 status_code, error_detail,
                 cache_read_tokens, cache_write_tokens, thinking, framework,
                 thread_id, step_index, turn_index, prev_action_id,
                 run_id, iteration, loop_flags, team, cache_write_1h_tokens, reasoning_tokens, pricing_evidence, budget_estimate_usd,
                 person_id, user_label)
            VALUES (?,?,?,?,?, ?,?,?,?,?, ?,?,?, ?,?,?,?,?, ?,?,?, ?,?,?,?, ?,?, ?,?,?,?, ?,?,?,?, ?,?,?,?, ?,?,?,?,?,?)
            """,
            (
                action_id, session_id, req.timestamp, req.model_id, req.provider,
                json.dumps(req.messages),
                json.dumps(req.tools) if req.tools is not None else None,
                resp.content,
                json.dumps(resp.tool_calls) if resp.tool_calls is not None else None,
                resp.stop_reason, resp.tokens_in, resp.tokens_out, round(resp.latency_ms),
                user_id, agent_name, app_id, parent_action_id, environment,
                req.system_prompt, req.temperature, req.max_tokens,
                json.dumps(req.tool_results) if req.tool_results is not None else None,
                resp.cost_usd, handoff_from, handoff_to,
                status_code, error_detail,
                resp.cache_read_tokens, resp.cache_write_tokens, resp.thinking,
                framework,
                thread_id, step_index, turn_index, prev_action_id,
                run_id, iteration, loop_flags, team,
                resp.cache_write_1h_tokens, resp.reasoning_tokens,
                json.dumps(price_evidence(req, resp), separators=(",", ":")), budget_estimate_usd, person_id, user_label,
            ),
        )
        if billing:
            def record(conn):
                conn.execute(*args)
                conn.execute(platform_admin.METER, billing)
            await self._atomic(record)
            return
        await self._db.execute(*args)
        await self._db.commit()

    async def history(self, request: History):
        columns = _RUN_AGGREGATE_COLUMNS if request.kind == "run" else _SESSION_COLUMNS
        sql, args = history_sql(request, columns, pg=False)
        async with self._db.execute(sql, args) as cur:
            return _history_page(await cur.fetchall(), request, pg=False)

    async def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._db.execute(
            f"""
            SELECT {_RUN_AGGREGATE_COLUMNS}
            FROM llm_calls
            WHERE run_id IN (
                SELECT run_id FROM llm_calls WHERE run_id IS NOT NULL
                GROUP BY run_id
                HAVING run_id NOT LIKE 'auto-run-%' OR MAX(iteration) >= 2 OR COUNT(*) >= 5
                ORDER BY MAX(timestamp) DESC, run_id DESC LIMIT ?
            )
            GROUP BY run_id
            ORDER BY last_call_at DESC, run_id DESC
            """,
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [_sqlite_run_row(r) for r in rows]

    async def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        async with self._db.execute(
            f"""
            SELECT {_RUN_AGGREGATE_COLUMNS}
            FROM llm_calls
            WHERE run_id = ?
            GROUP BY run_id
            """,
            (run_id,),
        ) as cur:
            row = await cur.fetchone()
        return _sqlite_run_row(row) if row else None

    async def get_run_iterations(self, run_id: str) -> list[dict[str, Any]]:
        async with self._db.execute(
            f"""
            SELECT {_ITERATION_AGGREGATE_COLUMNS}
            FROM llm_calls
            WHERE run_id = ?
            GROUP BY iteration
            ORDER BY iteration ASC
            """,
            (run_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [_iteration_row(dict(r)) for r in rows]

    async def get_flagged_calls(self, run_id: str) -> list[dict[str, Any]]:
        async with self._db.execute(
            f"SELECT {_FLAGGED_CALL_COLUMNS} FROM llm_calls "
            "WHERE run_id = ? AND loop_flags IS NOT NULL ORDER BY timestamp ASC",
            (run_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [_flagged_row(dict(r)) for r in rows]

    async def save_tool_executions(self, executions: list[dict[str, Any]]) -> None:
        if not executions:
            return
        # A delayed tool result must not recreate arguments after erasure.
        # Standalone telemetry has no parent IDs and is still accepted.
        await self._db.executemany(
            """
            INSERT INTO tool_executions
                (tool_call_id, tool_name, arguments, issued_by_action_id,
                 resolved_by_action_id, session_id, thread_id,
                 latency_ms, is_error, timestamp)
            SELECT ?1,?2,?3,?4,?5,?6,?7,?8,?9,?10
            WHERE (?4 IS NULL OR EXISTS (SELECT 1 FROM llm_calls WHERE action_id = ?4))
              AND (?5 IS NULL OR EXISTS (SELECT 1 FROM llm_calls WHERE action_id = ?5))
            """,
            [
                (
                    e.get("tool_call_id"), e.get("tool_name"),
                    _as_json_text(e.get("arguments")),
                    e.get("issued_by_action_id"), e.get("resolved_by_action_id"),
                    e.get("session_id"), e.get("thread_id"),
                    e.get("latency_ms"),
                    None if e.get("is_error") is None else int(bool(e.get("is_error"))),
                    e.get("timestamp"),
                )
                for e in executions
            ],
        )
        await self._db.commit()

    async def get_tool_executions(self, session_id: str) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT * FROM tool_executions WHERE session_id = ? ORDER BY timestamp ASC",
            (session_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def save_gateway_call(self, row: dict[str, Any]) -> None:
        marks = ",".join("?" * len(_GATEWAY_CALL_COLUMNS))
        await self._db.execute(
            f"INSERT INTO gateway_tool_calls ({', '.join(_GATEWAY_CALL_COLUMNS)}) VALUES ({marks})",
            _gateway_call_tuple(row))
        await self._db.commit()

    async def finish_gateway_call(self, call_id, *, outcome, reason, result, latency_ms, truncated) -> int:
        cur = await self._db.execute(
            "UPDATE gateway_tool_calls SET outcome = ?, reason = ?, result = ?, latency_ms = ?, "
            "truncated = MAX(truncated, ?) WHERE id = ?",
            (outcome, reason, None if result is None else json.dumps(result, ensure_ascii=False),
             latency_ms, int(bool(truncated)), call_id))
        await self._db.commit()
        return cur.rowcount

    async def get_gateway_calls(self, session_id: str) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT * FROM gateway_tool_calls WHERE session_id = ? ORDER BY timestamp ASC, id ASC",
            (session_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [_gateway_call_row(dict(r)) for r in rows]

    async def search_gateway_calls(self, query, limit=50, *, before=None):
        args = (f"%{query}%", limit, *(before or ()))
        async with self._db.execute(_gateway_search_sql(pg=False, paged=before is not None), args) as cur:
            rows = await cur.fetchall()
        return [_gateway_call_row(dict(r)) for r in rows]

    async def get(self, action_id: str) -> Optional[dict[str, Any]]:
        async with self._db.execute(
            "SELECT * FROM llm_calls WHERE action_id = ?", (action_id,)
        ) as cur:
            row = await cur.fetchone()
        return _sqlite_row(row) if row else None

    async def get_session(self, session_id: str) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT * FROM llm_calls WHERE session_id = ? ORDER BY timestamp ASC",
            (session_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [_sqlite_row(r) for r in rows]

    async def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._db.execute(
            f"""
            SELECT {_SESSION_COLUMNS}
            FROM llm_calls
            WHERE session_id IN (
                SELECT session_id FROM llm_calls WHERE session_id IS NOT NULL
                GROUP BY session_id
                ORDER BY MAX(timestamp) DESC, session_id DESC LIMIT ?
            )
            GROUP BY session_id
            ORDER BY last_call_at DESC, session_id DESC
            """,
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [_sqlite_session_row(r) for r in rows]

    async def list_event_only_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._db.execute(
            """
            SELECT e.session_id,
                   COUNT(*)         AS event_count,
                   MIN(e.timestamp) AS started_at,
                   MAX(e.timestamp) AS last_call_at,
                   MAX(e.source)    AS source
            FROM agent_events e
            WHERE NOT EXISTS (SELECT 1 FROM llm_calls c WHERE c.session_id = e.session_id)
            GROUP BY e.session_id
            ORDER BY last_call_at DESC
            LIMIT ?
            """,
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [_event_only_session_row(dict(r)) for r in rows]

    async def search(self, query: str, limit: int = 50, *, filters=None, projects=None):
        sql, params = _search_sql(query, limit, pg=False, filters=filters or {}, projects=projects)
        async with self._db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [_sqlite_row(r) for r in rows]

    async def get_session_cost(self, session_id: str) -> float:
        async with self._db.execute(
            f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE session_id = ? AND status_code = 200",
            (session_id,),
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row else 0.0

    async def get_agent_cost(self, agent_name: str, since_ts: float) -> float:
        async with self._db.execute(
            f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE agent_name = ? AND timestamp >= ? AND status_code = 200",
            (agent_name, since_ts),
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row else 0.0

    async def get_user_cost(self, user_id: str, since_ts: float) -> float:
        async with self._db.execute(
            f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE user_id = ? AND timestamp >= ? AND status_code = 200",
            (user_id, since_ts),
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row else 0.0

    async def get_team_cost(self, team: str, since_ts: float) -> float:
        async with self._db.execute(
            f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE team = ? AND timestamp >= ? AND status_code = 200",
            (team, since_ts),
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row else 0.0

    async def get_team_budgets(self) -> dict[str, float]:
        async with self._db.execute(
            "SELECT name, MIN(budget_daily) AS budget FROM api_tokens "
            "WHERE role = 'ingest' AND revoked_at IS NULL AND budget_daily IS NOT NULL "
            "GROUP BY name",
        ) as cur:
            rows = await cur.fetchall()
        return {r["name"]: float(r["budget"]) for r in rows}

    async def get_team_costs(self, teams: list[str], since_ts: float) -> dict[str, float]:
        async with self._db.execute(
            f"SELECT team, SUM({BUDGET_COST}) AS spent FROM llm_calls "
            "WHERE timestamp >= ? AND status_code = 200 "
            "AND team IN (SELECT value FROM json_each(?)) GROUP BY team",
            (since_ts, json.dumps(teams)),
        ) as cur:
            return {r["team"]: float(r["spent"] or 0) for r in await cur.fetchall()}

    async def get_token_rows(self, scope: str, value: str) -> list[dict[str, Any]]:
        if scope not in ("session_id", "run_id", "action_id"):
            raise ValueError(f"invalid what-if scope: {scope!r}")
        async with self._db.execute(
            f"""
            SELECT model_id, provider, tokens_in, tokens_out,
                   cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, cost_usd, status_code, error_detail
            FROM llm_calls WHERE {scope} = ?
            """,
            (value,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def hidden_groups(self, kind, refs, projects):
        hidden = hidden_members(kind, *(f"IN (SELECT value FROM json_each(?{n}))" for n in (1, 2)))
        query = f"SELECT DISTINCT * FROM ({hidden}) denied"
        async with self._db.execute(query, (json.dumps(refs), json.dumps(list(projects)))) as cur:
            return {row[0] for row in await cur.fetchall()}

    async def iter_report_sessions(self, since_ts: float, *, totals: bool,
                                   session_ids: Optional[list[str]] = None, projects=None) -> AsyncIterator[dict]:
        query = _report_sessions_sql(pg=False, totals=totals, scoped=session_ids is not None,
                                     projects=projects)
        args = (since_ts,) if session_ids is None else (since_ts, json.dumps(session_ids))
        if projects is not None:
            args += (json.dumps(list(projects)),)
        async with self._db.execute(query, args) as cur:
            while rows := await cur.fetchmany(512):
                for row in rows:
                    yield dict(row)

    async def reprice_unpriced(self, price) -> int:
        async with self._db.execute(_UNPRICED_CALLS) as cur:
            updates = _repriced_calls(await cur.fetchall(), price)
        if updates:
            await self._db.executemany(
                "UPDATE llm_calls SET cost_usd = ?, pricing_evidence = ? "
                "WHERE action_id = ? AND cost_usd IS NULL", updates)
            await self._db.commit()
        return len(updates)

    async def get_run_calls(self, run_id: str) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT * FROM llm_calls WHERE run_id = ? ORDER BY timestamp ASC",
            (run_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [_sqlite_row(r) for r in rows]

    async def start_replays(self, jobs, calls):
        await self._db.executemany(
            _REPLAY_INSERT + "(?,?,?,?,?,?,?,?,?,?,?,?)", [row for job in jobs for row in _replay_rows(job, calls)])
        await self._db.commit()

    async def record_replay(self, job_id, position, step):
        await self._db.execute(
            "UPDATE replay_steps SET status = ?, replay_action_id = ? "
            "WHERE job_id = ? AND position_in_job = ?",
            (step["status"], step.get("replay_action_id"), job_id, position))
        await self._db.commit()

    async def list_replays(self, **filters):
        sql, params = _replay_list(filters, pg=False)
        async with self._db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def replay_steps(self, job_id):
        async with self._db.execute(
            _REPLAY_DETAIL + "? ORDER BY position_in_job", (job_id,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def set_label(self, scope, ref_id, name=None, pinned=None, project=None,
                        budget_usd=None, icon=None, color=None):
        import time as _time
        row = await self._get_label(scope, ref_id)
        merged = {
            "name": row.get("name") if name is None else (name or None),
            "pinned": bool(row.get("pinned")) if pinned is None else bool(pinned),
            "project": row.get("project") if project is None else (project or None),
            "budget_usd": (row.get("budget_usd") if budget_usd is None
                           else (float(budget_usd) or None)),
            "icon": row.get("icon") if icon is None else (icon or None),
            "color": row.get("color") if color is None else (color or None),
        }
        await self._db.execute(
            "INSERT INTO labels (scope, ref_id, name, pinned, project, budget_usd, "
            "icon, color, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(scope, ref_id) DO UPDATE SET name=excluded.name, "
            "pinned=excluded.pinned, project=excluded.project, "
            "budget_usd=excluded.budget_usd, icon=excluded.icon, "
            "color=excluded.color, updated_at=excluded.updated_at",
            (scope, ref_id, merged["name"], 1 if merged["pinned"] else 0,
             merged["project"], merged["budget_usd"], merged["icon"],
             merged["color"], _time.time()),
        )
        await self._db.commit()
        return {"scope": scope, "ref_id": ref_id, **merged}

    async def _get_label(self, scope: str, ref_id: str) -> dict[str, Any]:
        async with self._db.execute(
            "SELECT name, pinned, project, budget_usd, icon, color FROM labels "
            "WHERE scope = ? AND ref_id = ?",
            (scope, ref_id),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else {}

    async def get_labels(self, scope: str) -> dict[str, dict[str, Any]]:
        async with self._db.execute(
            "SELECT ref_id, name, pinned, project, budget_usd, icon, color, updated_at "
            "FROM labels WHERE scope = ?",
            (scope,),
        ) as cur:
            rows = await cur.fetchall()
        return {r["ref_id"]: {"name": r["name"], "pinned": bool(r["pinned"]),
                              "budget_usd": r["budget_usd"],
                              "project": r["project"],
                              "icon": r["icon"], "color": r["color"],
                              "updated_at": r["updated_at"]} for r in rows}

    async def delete_label(self, scope: str, ref_id: str) -> int:
        cur = await self._db.execute(
            "DELETE FROM labels WHERE scope = ? AND ref_id = ?", (scope, ref_id))
        await self._db.commit()
        return cur.rowcount

    async def get_unattributed_calls(self, limit=500, after=None) -> list[dict[str, Any]]:
        where = "(framework IS NULL OR agent_name IS NULL)"
        params: list = []
        if after is not None:
            where += " AND (timestamp > ? OR (timestamp = ? AND action_id > ?))"
            params += [after[0], after[0], after[1]]
        async with self._db.execute(
            f"SELECT action_id, timestamp, system_prompt, messages FROM llm_calls"
            f" WHERE {where} ORDER BY timestamp ASC, action_id ASC LIMIT ?",
            (*params, limit),
        ) as cur:
            rows = await cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if isinstance(d.get("messages"), str):
                with contextlib.suppress(Exception):
                    d["messages"] = json.loads(d["messages"])
            out.append(with_system_prompt(d))
        return out

    async def update_attribution(self, action_id, framework, agent_name) -> None:
        await self._db.execute(
            "UPDATE llm_calls SET framework = COALESCE(framework, ?),"
            " agent_name = COALESCE(agent_name, ?) WHERE action_id = ?",
            (framework, agent_name, action_id))
        await self._db.commit()

    async def list_projects(self) -> list[str]:
        async with self._db.execute(
            "SELECT DISTINCT project AS p FROM labels WHERE project IS NOT NULL "
            "UNION SELECT DISTINCT ref_id AS p FROM labels WHERE scope = 'project' "
            "ORDER BY p",
        ) as cur:
            rows = await cur.fetchall()
        return [r["p"] for r in rows]

    async def project_assignments(self) -> dict[str, dict[str, str]]:
        assigned = {"session": {}, "run": {}}
        async with self._db.execute(_PROJECT_ASSIGNMENTS) as cur:
            while rows := await cur.fetchmany(512):
                for kind, ref, project in rows:
                    assigned[kind][ref] = project
        return assigned

    async def get_project_rules(self) -> dict[str, str]:
        """app_id → project, from declared projects bound to an app. A
        declared project's marker row lives in labels with scope='project',
        ref_id=<project name>, and the bound app id in the name column."""
        async with self._db.execute(
            "SELECT ref_id, name FROM labels WHERE scope = 'project' AND name IS NOT NULL "
            "ORDER BY updated_at, ref_id",
        ) as cur:
            rows = await cur.fetchall()
        return {r["name"]: r["ref_id"] for r in rows}

    async def rename_project(self, old: str, new: str) -> int:
        cur = await self._db.execute(
            "UPDATE labels SET project = ? WHERE project = ?", (new, old))
        moved = cur.rowcount
        await self._db.execute(
            "UPDATE OR REPLACE labels SET ref_id = ? WHERE scope = 'project' AND ref_id = ?",
            (new, old))
        await self._db.commit()
        return moved

    async def unfile_project(self, name: str) -> int:
        cur = await self._db.execute(
            "UPDATE labels SET project = NULL WHERE project = ?", (name,))
        unfiled = cur.rowcount
        await self._db.execute(
            "DELETE FROM labels WHERE scope = 'project' AND ref_id = ?", (name,))
        await self._db.commit()
        return unfiled

    async def mark_run_ended(self, run_id: str, ended_at: float) -> None:
        await self._db.execute(
            "INSERT INTO run_markers (run_id, ended_at) VALUES (?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET ended_at = excluded.ended_at",
            (run_id, ended_at),
        )
        await self._db.commit()

    async def get_run_signatures(self, min_last_seen: float) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT app_key, digest, run_id, iteration, last_seen "
            "FROM run_signatures WHERE last_seen >= ?",
            (min_last_seen,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def upsert_run_signature(self, app_key: str, digest: str, run_id: str,
                                   iteration: Optional[int], last_seen: float) -> None:
        await self._db.execute(
            "INSERT INTO run_signatures (app_key, digest, run_id, iteration, last_seen) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(app_key, digest) DO UPDATE SET "
            "run_id = excluded.run_id, iteration = excluded.iteration, "
            "last_seen = excluded.last_seen",
            (app_key, digest, run_id, iteration, last_seen),
        )
        await self._db.commit()

    async def get_run_recent_cost(self, run_id: str, since_ts: float) -> float:
        async with self._db.execute(
            f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls "
            "WHERE run_id = ? AND timestamp >= ?",
            (run_id, since_ts),
        ) as cur:
            return float((await cur.fetchone())[0] or 0)

    async def get_run_end_markers(self, run_ids: list[str]) -> dict[str, float]:
        if not run_ids:
            return {}
        placeholders = ",".join("?" for _ in run_ids)
        async with self._db.execute(
            f"SELECT run_id, ended_at FROM run_markers WHERE run_id IN ({placeholders})",
            tuple(run_ids),
        ) as cur:
            return {r[0]: r[1] for r in await cur.fetchall()}

    async def get_period_cost(self, since_ts: float) -> float:
        async with self._db.execute(
            f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE timestamp >= ? AND status_code = 200",
            (since_ts,),
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row else 0.0

    async def get_estimated_cost(self, since_ts: float, kind: Optional[str] = None,
                                 ref: Optional[str] = None) -> float:
        where, args = "", [since_ts]
        if kind is not None:
            where = f" AND {governance_store._COLUMNS[kind]} = ?"
            args.append(ref)
        async with self._db.execute(
            "SELECT COALESCE(SUM(budget_estimate_usd), 0) FROM llm_calls "
            f"WHERE cost_usd IS NULL AND status_code = 200 AND timestamp >= ?{where}", args,
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row else 0.0

    async def get_report_aggregates(self, since_ts: float,
                                    tz_offset_minutes: int = 0,
                                    session_ids: Optional[list[str]] = None, *,
                                    models_only: bool = False) -> dict[str, list[dict[str, Any]]]:
        result = {"daily": [], "models": [], "agents": [], "teams": []}
        if session_ids == []:
            return result
        queries = _report_queries(pg=False, scoped=session_ids is not None,
                                  tz_offset_minutes=tz_offset_minutes, models_only=models_only)
        args = (since_ts,) if session_ids is None else (since_ts, json.dumps(session_ids))
        for key, query in queries.items():
            async with self._db.execute(query, args) as cur:
                result[key] = [_report_row(dict(r)) for r in await cur.fetchall()]
        return result

    async def session_filing_keys(self) -> list[dict[str, Any]]:
        async with self._db.execute(_SESSION_FILING_KEYS) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def _delete_records(self, target: str | list[str], *, user: bool) -> dict[str, int]:
        return await self._atomic_delete(_record_deletes(user=user, pg=False),
                                         target if user else json.dumps(target))

    async def _atomic_delete(self, statements: dict[str, str], target) -> dict[str, int]:
        # This connection is shared with the capture worker. Queue the whole
        # savepoint in one aiosqlite operation so another task's commit cannot
        # split the delete, or be rolled back along with a failed delete.
        def erase():
            conn = self._db._conn
            conn.execute("SAVEPOINT erase_records")
            try:
                return {key: conn.execute(sql, (target,)).rowcount for key, sql in statements.items()}
            except Exception:
                conn.execute("ROLLBACK TO erase_records")
                raise
            finally:
                conn.execute("RELEASE erase_records")

        return await self._db._execute(erase)

    async def save_agent_events(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        await self._db.executemany(
            """
            INSERT OR REPLACE INTO agent_events
                (id, session_id, agent_id, agent_type, event, outcome, tool_name, tool_use_id,
                 tool_input, tool_response, reason, duration_ms, prompt_id, cwd, source, detail, timestamp,
                 parent_id, person_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [_agent_event_tuple(e) for e in events],
        )
        await self._db.commit()

    async def get_agent_events(self, session_id: str, limit: int = 2000) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT * FROM agent_events WHERE session_id = ? ORDER BY timestamp ASC, rowid ASC LIMIT ?",
            (session_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [_agent_event_row(dict(r)) for r in rows]

    async def count_agent_events(self, session_ids: list[str]) -> dict[str, int]:
        if not session_ids:
            return {}
        marks = ",".join("?" for _ in session_ids)
        async with self._db.execute(
            f"SELECT session_id, COUNT(*) AS n FROM agent_events WHERE session_id IN ({marks}) GROUP BY session_id",
            session_ids,
        ) as cur:
            rows = await cur.fetchall()
        return {r["session_id"]: r["n"] for r in rows}

    async def ping(self) -> None:
        # A constant SELECT succeeds even while the database is exclusively locked.
        async with self._db.execute("SELECT 1 FROM llm_calls LIMIT 1") as cur:
            await cur.fetchone()

    async def create_token(self, token_id, name, token_hash, role, created_at, expires_at,
                           budget_daily=None, policy=None, entitlements=None, person_id=None) -> None:
        lists = _policy_columns(policy)
        await self._db.execute(
            "INSERT INTO api_tokens (token_id, name, token_hash, role, created_at, expires_at, "
            "budget_daily, allow_models, deny_models, allow_providers, deny_providers, entitlements, person_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (token_id, name, token_hash, role, created_at, expires_at, budget_daily, *lists, entitlements, person_id),
        )
        await self._db.commit()

    async def get_token_by_hash(self, token_hash: str) -> Optional[dict[str, Any]]:
        async with self._db.execute(
            _OWNED_TOKEN + "WHERE t.token_hash = ?", (token_hash,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def list_tokens(self) -> list[dict[str, Any]]:
        async with self._db.execute(
            _OWNED_TOKEN + "ORDER BY t.created_at DESC"
        ) as cur:
            rows = await cur.fetchall()
        return [_listed_token(dict(r)) for r in rows]

    async def revoke_token(self, token_id: str, revoked_at: float) -> int:
        async with self._db.execute(
            "UPDATE api_tokens SET revoked_at = ? WHERE token_id = ? AND revoked_at IS NULL",
            (revoked_at, token_id),
        ) as cur:
            updated = cur.rowcount
        await self._db.commit()
        return updated

    async def purge_older_than(self, cutoff_ts: float) -> int:
        counts = await self._atomic_delete(_retention_deletes(pg=False), cutoff_ts)
        return counts["calls_deleted"]

    async def upsert_person(self, issuer, subject, *, email, name, role, groups, projects, now):
        async with self._db.execute(
            "SELECT id FROM people WHERE issuer = ? AND subject = ?", (issuer, subject)
        ) as cur:
            row = await cur.fetchone()
        person_id = row["id"] if row else str(uuid.uuid4())
        scope = json.dumps(list(projects)) if projects is not None else None
        await self._db.execute(
            "INSERT INTO people (id, issuer, subject, email, name, role, groups, projects, "
            "created_at, last_login_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(issuer, subject) DO UPDATE SET email=excluded.email, name=excluded.name, "
            "role=excluded.role, groups=excluded.groups, projects=excluded.projects, "
            "last_login_at=excluded.last_login_at",
            (person_id, issuer, subject, email, name, role, json.dumps(list(groups)), scope,
             now, now),
        )
        await self._db.commit()
        return await self.get_person(person_id)

    async def get_person(self, person_id: str) -> Optional[dict[str, Any]]:
        async with self._db.execute("SELECT * FROM people WHERE id = ?", (person_id,)) as cur:
            row = await cur.fetchone()
        return _person_row(dict(row)) if row else None

    async def list_people(self) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM signins s WHERE s.person_id = p.id "
            "AND s.revoked_at IS NULL AND s.expires_at > ?) AS active_signins "
            "FROM people p ORDER BY last_login_at DESC", (time.time(),)
        ) as cur:
            rows = await cur.fetchall()
        return [_person_row(dict(r)) for r in rows]

    async def create_signin(self, signin_id, person_id, *, now, expires_at, client) -> None:
        await self._db.execute(
            "INSERT INTO signins (id, person_id, created_at, last_seen_at, expires_at, client) "
            "VALUES (?,?,?,?,?,?)", (signin_id, person_id, now, now, expires_at, client))
        await self._db.commit()

    async def get_signin(self, signin_id: str) -> Optional[dict[str, Any]]:
        async with self._db.execute(
            "SELECT s.id, s.person_id, s.created_at, s.last_seen_at, s.expires_at, s.client, "
            "p.role, p.email, p.name, p.projects, p.issuer FROM signins s JOIN people p ON p.id = s.person_id "
            "WHERE s.id = ? AND s.revoked_at IS NULL AND p.removed_at IS NULL", (signin_id,)
        ) as cur:
            row = await cur.fetchone()
        return _signin_scope(dict(row)) if row else None

    async def touch_signin(self, signin_id: str, now: float) -> None:
        await self._db.execute("UPDATE signins SET last_seen_at = ? WHERE id = ?", (now, signin_id))
        await self._db.commit()

    async def revoke_signin(self, signin_id: str, now: float) -> int:
        cur = await self._db.execute(
            "UPDATE signins SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now, signin_id))
        await self._db.commit()
        return cur.rowcount

    async def _change(self, query: str, args: list) -> int:
        cur = await self._db.execute(query, args)
        await self._db.commit()
        return cur.rowcount

    async def remove_person(self, person_id: str, now: float) -> dict[str, int]:
        return await self._atomic_delete(_leaving(now, pg=False), person_id)

    async def restore_person(self, person_id: str) -> int:
        cur = await self._db.execute(
            "UPDATE people SET removed_at = NULL WHERE id = ? AND removed_at IS NOT NULL", (person_id,))
        await self._db.commit()
        return cur.rowcount

    async def revoke_signins_for(self, person_id: str, now: float) -> int:
        cur = await self._db.execute(
            "UPDATE signins SET revoked_at = ? WHERE person_id = ? AND revoked_at IS NULL",
            (now, person_id))
        await self._db.commit()
        return cur.rowcount

    async def add_notification(self, row: dict[str, Any]) -> None:
        await self._db.execute(
            "INSERT INTO notifications (id, timestamp, type, target_kind, target_id, summary, "
            "format, status, attempts, delivered_at, error, key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["id"], row["timestamp"], row["type"], row.get("target_kind"),
             row.get("target_id"), row.get("summary"), row.get("format"), row["status"],
             row.get("attempts", 0), row.get("delivered_at"), row.get("error"), row.get("key")),
        )
        await self._db.commit()

    async def update_notification(self, notification_id, *, status, attempts,
                                  delivered_at, error) -> None:
        await self._db.execute(
            "UPDATE notifications SET status = ?, attempts = ?, delivered_at = ?, error = ? "
            "WHERE id = ?",
            (status, attempts, delivered_at, error, notification_id),
        )
        await self._db.commit()

    async def list_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT * FROM notifications ORDER BY timestamp DESC LIMIT ?", (int(limit),)
        ) as cur:
            rows = await cur.fetchall()
        return [_notification_row(dict(r)) for r in rows]

    async def notified_targets(self, types: tuple[str, ...]) -> set[str]:
        if not types:
            return set()
        marks = ",".join("?" for _ in types)
        async with self._db.execute(
            f"SELECT DISTINCT target_id FROM notifications WHERE type IN ({marks}) "
            "AND target_id IS NOT NULL", tuple(types)
        ) as cur:
            rows = await cur.fetchall()
        return {r[0] for r in rows}

    async def list_audit(self, limit: int = 100, *, action: Optional[str] = None,
                         actor: Optional[str] = None, target: Optional[str] = None,
                         since: Optional[float] = None, until: Optional[float] = None,
                         before_seq: Optional[int] = None) -> list[dict[str, Any]]:
        where, params = _audit_filters(action, actor, target, since, until, before_seq, "?")
        async with self._db.execute(
            f"SELECT * FROM audit_log{where} ORDER BY timestamp DESC, seq DESC LIMIT ?",
            (*params, limit),
        ) as cur:
            rows = await cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["timestamp"] = _unix_to_iso(d["timestamp"])
            out.append(d)
        return out

    async def audit_rows_ascending(self) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT * FROM audit_log WHERE seq IS NOT NULL ORDER BY seq ASC"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def count_pre_chain_audit(self) -> int:
        async with self._db.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE seq IS NULL"
        ) as cur:
            row = await cur.fetchone()
        return int(row["n"] if row else 0)

    async def close(self) -> None:
        await self._db.close()


def _audit_filters(action, actor, target, since, until, before_seq, ph: str):
    """WHERE clause and params for list_audit on either backend; `ph` is the
    placeholder style ("?" for SQLite, "$" for Postgres, numbered)."""
    clauses: list[str] = []
    params: list[Any] = []

    def p() -> str:
        return "?" if ph == "?" else f"${len(params)}"

    for value, clause in (
        (action, "action = {}"),
        (actor, "actor = {}"),
        (f"%{target}%" if target else None, "target LIKE {}"),
        (float(since) if since is not None else None, "timestamp >= {}"),
        (float(until) if until is not None else None, "timestamp <= {}"),
        (int(before_seq) if before_seq is not None else None, "seq < {}"),
    ):
        if value is None or value == "":
            continue
        params.append(value)
        clauses.append(clause.format(p()))
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _sqlite_row(row) -> dict[str, Any]:
    d = dict(row)
    for field in ("messages", "tools", "tool_calls", "tool_results", "pricing_evidence"):
        if d.get(field):
            d[field] = json.loads(d[field])
    d["timestamp"] = _unix_to_iso(d["timestamp"])
    if d.get("cost_usd") is None and (d.get("error_detail") or "").startswith("blocked:"):
        d["cost_usd"] = 0.0  # local refusals before explicit zero-cost storage
    return with_system_prompt(d)


def _sqlite_session_row(row) -> dict[str, Any]:
    d = dict(row)
    d["started_at"] = _unix_to_iso(d["started_at"])
    if "last_call_at" in d:
        d["last_call_at"] = _unix_to_iso(d["last_call_at"])
    return d


# Who the on-machine record came from, when the proxy saw no call to name
# the agent itself. Hooks and transcripts are Claude Code's; telemetry
# names its own service.
_EVENT_SOURCE_AGENT = {"hook": "claude-code", "transcript": "claude-code", "otel": "claude-code"}


def _event_only_session_row(d: dict) -> dict[str, Any]:
    """A session row shaped like list_sessions, for a session that exists
    only in the agent's own record. Timestamps may be unix (sqlite) or
    already strings/datetimes (postgres); _unix_to_iso handles both."""
    started, last = d.get("started_at"), d.get("last_call_at")
    return {
        "session_id": d["session_id"],
        "call_count": 0, "unpriced_calls": 0,
        "event_count": int(d.get("event_count") or 0),
        "started_at": _unix_to_iso(started) if isinstance(started, (int, float)) else started,
        "last_call_at": _unix_to_iso(last) if isinstance(last, (int, float)) else last,
        "total_latency_ms": None, "total_tokens_in": None, "total_tokens_out": None,
        "total_cost_usd": None, "model_id": None,
        "agent_name": _EVENT_SOURCE_AGENT.get(d.get("source") or ""),
        "user_id": None, "environment": None, "team": None, "app_id": None, "run_id": None,
        "error_count": 0, "blocked_count": 0,
    }


def _agent_event_tuple(e: dict) -> tuple:
    return (
        e["id"], e["session_id"], e.get("agent_id"), e.get("agent_type"), e["event"], e.get("outcome"),
        e.get("tool_name"), e.get("tool_use_id"), e.get("tool_input"), e.get("tool_response"),
        e.get("reason"), e.get("duration_ms"), e.get("prompt_id"), e.get("cwd"), e.get("source", "hook"),
        e.get("detail"), float(e["timestamp"]), e.get("parent_id"), e.get("person_id"),
    )


def _agent_event_row(d: dict) -> dict:
    d["timestamp"] = _to_iso(d["timestamp"]) if d.get("timestamp") is not None else None
    if isinstance(d.get("detail"), str):
        with contextlib.suppress(Exception):
            d["detail"] = json.loads(d["detail"])
    d.pop("rowid", None)
    return d


_GATEWAY_CALL_COLUMNS = (
    "id", "timestamp", "latency_ms", "agent", "token_id", "issuer", "attributes", "server", "tool", "kind",
    "session_id", "run_id", "user_id", "arguments", "result", "outcome", "reason", "decided_by", "truncated", "tool_session",
    "person_id", "user_label")
_GATEWAY_CALL_TABLE = """
    CREATE TABLE IF NOT EXISTS gateway_tool_calls (
        id          TEXT PRIMARY KEY,
        timestamp   {real} NOT NULL,
        latency_ms  {real},
        agent       TEXT NOT NULL,
        token_id    TEXT,
        issuer      TEXT,
        attributes  TEXT,
        server      TEXT NOT NULL,
        tool        TEXT,
        kind        TEXT NOT NULL,
        session_id  TEXT,
        run_id      TEXT,
        user_id     TEXT,
        arguments   TEXT,
        result      TEXT,
        outcome     TEXT NOT NULL,
        reason      TEXT,
        decided_by  TEXT,
        truncated   INTEGER NOT NULL DEFAULT 0,
        tool_session TEXT,
        person_id   TEXT,
        user_label  TEXT
    )
"""
_GATEWAY_CALL_INDEXES = (
    "CREATE INDEX IF NOT EXISTS gateway_tool_calls_session_idx ON gateway_tool_calls (session_id, timestamp)",
    "CREATE INDEX IF NOT EXISTS gateway_tool_calls_time_idx ON gateway_tool_calls (timestamp, id)",
    "CREATE INDEX IF NOT EXISTS gateway_tool_calls_user_idx ON gateway_tool_calls (user_id) WHERE user_id IS NOT NULL",
)
_GATEWAY_SEARCH_FIELDS = ("tool", "server", "agent", "arguments", "result")


def _gateway_call_tuple(row: dict) -> tuple:
    def text(key):
        value = row.get(key)
        return None if value is None else json.dumps(value, ensure_ascii=False)
    return (row["id"], row["timestamp"], row.get("latency_ms"), row["agent"], row.get("token_id"),
            row.get("issuer"), text("attributes"), row["server"], row.get("tool"), row["kind"],
            row.get("session_id"), row.get("run_id"), row.get("user_id"), text("arguments"), text("result"),
            row["outcome"], row.get("reason"), text("decided_by"), int(bool(row.get("truncated"))),
            row.get("tool_session"), row.get("person_id"), row.get("user_label"))


def _gateway_call_row(row: dict) -> dict:
    """The stored row as the API returns it, the same on both databases."""
    for key in ("attributes", "arguments", "result", "decided_by"):
        if isinstance(row.get(key), str):
            row[key] = json.loads(row[key])
    row["truncated"] = bool(row.get("truncated"))
    row["timestamp_unix"] = row["timestamp"]  # exact, for paging
    row["timestamp"] = _dt.datetime.fromtimestamp(row["timestamp"], _dt.timezone.utc).isoformat()
    return row


def _gateway_search_sql(*, pg: bool, paged: bool) -> str:
    mark = (lambda n: f"${n}") if pg else (lambda n: f"?{n}")
    op = "ILIKE" if pg else "LIKE"
    text = " OR ".join(f"{field} {op} {mark(1)}" for field in _GATEWAY_SEARCH_FIELDS)
    page = f" AND (timestamp < {mark(3)} OR (timestamp = {mark(3)} AND id < {mark(4)}))" if paged else ""
    return (f"SELECT * FROM gateway_tool_calls WHERE ({text}){page} "
            f"ORDER BY timestamp DESC, id DESC LIMIT {mark(2)}")


def _as_json_text(value) -> Optional[str]:
    """Tool arguments arrive as a JSON string (OpenAI) or a dict (Anthropic
    tool_use input) — store one canonical text form."""
    if value is None or isinstance(value, str):
        return value
    try:
        return json.dumps(value)
    except Exception:
        return str(value)


def _sqlite_run_row(row) -> dict[str, Any]:
    d = dict(row)
    d["started_at"] = _unix_to_iso(d["started_at"])
    d["last_call_at"] = _unix_to_iso(d["last_call_at"])
    return d


def _unix_to_iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(
        ts, tz=datetime.timezone.utc
    ).isoformat()


# ── Postgres ─────────────────────────────────────────────────────────────────

class _PostgresStore(governance_store.PostgresGovernance, dataset_store.PostgresDatasets, Store):

    def __init__(self, pool) -> None:
        self._pool = pool

    @classmethod
    async def _connect(cls, dsn: str, *, leader=None) -> "_PostgresStore":
        import asyncpg
        pool = await asyncpg.create_pool(dsn, min_size=2, max_size=10,
                                         setup=leader.check_connection if leader else None)
        try:
            await cls._initialize(pool, leader)
        except BaseException:
            pool.terminate()
            raise
        return cls(pool)

    @staticmethod
    async def _initialize(pool, leader):
        async with pool.acquire() as conn, conn.transaction():
            # Serialize schema creation when multiple managed workers cold-start together.
            await conn.execute("SELECT pg_advisory_xact_lock(9767, 1)")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS llm_calls (
                    action_id   TEXT        PRIMARY KEY,
                    session_id  TEXT,
                    timestamp   TIMESTAMPTZ NOT NULL,
                    model_id    TEXT        NOT NULL,
                    provider    TEXT        NOT NULL,
                    messages    JSONB       NOT NULL,
                    tools       JSONB,
                    content     TEXT,
                    tool_calls  JSONB,
                    stop_reason TEXT,
                    tokens_in   INTEGER,
                    tokens_out  INTEGER,
                    latency_ms  DOUBLE PRECISION
                )
            """)
            await conn.execute("""
                CREATE INDEX IF NOT EXISTS llm_calls_ts_idx
                ON llm_calls (timestamp)
            """)
            # Ids are opaque strings (the session_id lesson, learned twice:
            # a UUID-typed action_id silently dropped non-UUID ids through
            # the fail-open save path), and SQLite's REAL is float8 while
            # Postgres reads REAL as float4, which quietly shaved cost
            # precision. Both migrations are no-ops when already applied.
            if await conn.fetchval(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'llm_calls' AND column_name = 'action_id'"
            ) != "text":
                await conn.execute("ALTER TABLE llm_calls ALTER COLUMN action_id TYPE TEXT")
            for statement in _REPLAY_SCHEMA + dataset_store.SCHEMA + governance_store.SCHEMA + inbox.SCHEMA + agent_checks.SCHEMA + platform_admin.SCHEMA:
                await conn.execute(statement)
            await conn.execute("ALTER TABLE eval_versions ADD COLUMN IF NOT EXISTS thresholds TEXT NOT NULL DEFAULT '{}'")
            await conn.execute("ALTER TABLE replay_steps ADD COLUMN IF NOT EXISTS initial_total INTEGER")
            await conn.execute("ALTER TABLE replay_steps ADD COLUMN IF NOT EXISTS dataset_version INTEGER")
            await conn.execute("ALTER TABLE replay_steps ADD COLUMN IF NOT EXISTS comparison_id TEXT")
            await conn.execute("ALTER TABLE llm_calls ALTER COLUMN latency_ms TYPE DOUBLE PRECISION")
            for col, col_type in _MIGRATION_COLUMNS:
                pg_type = ("JSONB" if col in ("tool_results",)
                           else "DOUBLE PRECISION" if col_type == "REAL"
                           else col_type)
                await conn.execute(
                    f"ALTER TABLE llm_calls ADD COLUMN IF NOT EXISTS {col} {pg_type}"
                )
            # Migrate legacy databases where session_id was a UUID column. Agent
            # session ids are arbitrary strings (e.g. "auto-2026-01-01" or a
            # human-readable run name), not UUIDs — a UUID column silently rejected
            # every non-UUID id. Convert in place; the guard avoids a needless table
            # rewrite on already-migrated databases.
            session_type = await conn.fetchval(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'llm_calls' AND column_name = 'session_id'"
            )
            if session_type == "uuid":
                await conn.execute(
                    "ALTER TABLE llm_calls ALTER COLUMN session_id TYPE TEXT "
                    "USING session_id::text"
                )
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS api_tokens (
                    token_id   TEXT PRIMARY KEY,
                    name       TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    role       TEXT NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL,
                    expires_at DOUBLE PRECISION,
                    budget_daily DOUBLE PRECISION,
                    revoked_at DOUBLE PRECISION,
                    allow_models TEXT,
                    deny_models TEXT,
                    allow_providers TEXT,
                    deny_providers TEXT
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS audit_log (
                    id           TEXT PRIMARY KEY,
                    timestamp    DOUBLE PRECISION NOT NULL,
                    actor_role   TEXT,
                    actor_source TEXT,
                    actor        TEXT,
                    action       TEXT NOT NULL,
                    target       TEXT,
                    details      TEXT,
                    client       TEXT
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS notifications (
                    id           TEXT PRIMARY KEY,
                    timestamp    DOUBLE PRECISION NOT NULL,
                    type         TEXT NOT NULL,
                    target_kind  TEXT,
                    target_id    TEXT,
                    summary      TEXT,
                    format       TEXT,
                    status       TEXT NOT NULL,
                    attempts     INTEGER DEFAULT 0,
                    delivered_at DOUBLE PRECISION,
                    error        TEXT,
                    key          TEXT
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notifications_ts ON notifications(timestamp)")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS people (
                    id            TEXT PRIMARY KEY,
                    issuer        TEXT NOT NULL,
                    subject       TEXT NOT NULL,
                    email         TEXT,
                    name          TEXT,
                    role          TEXT NOT NULL,
                    groups        TEXT,
                    projects      TEXT,
                    created_at    DOUBLE PRECISION NOT NULL,
                    last_login_at DOUBLE PRECISION NOT NULL,
                    UNIQUE (issuer, subject)
                )
            """)
            await conn.execute("ALTER TABLE people ADD COLUMN IF NOT EXISTS projects TEXT")
            await conn.execute("ALTER TABLE people ADD COLUMN IF NOT EXISTS removed_at DOUBLE PRECISION")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS signins (
                    id           TEXT PRIMARY KEY,
                    person_id    TEXT NOT NULL,
                    created_at   DOUBLE PRECISION NOT NULL,
                    last_seen_at DOUBLE PRECISION NOT NULL,
                    expires_at   DOUBLE PRECISION NOT NULL,
                    client       TEXT,
                    revoked_at   DOUBLE PRECISION
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS invites (
                    id          TEXT PRIMARY KEY,
                    token_hash  TEXT NOT NULL UNIQUE,
                    who         TEXT,
                    role        TEXT NOT NULL,
                    projects    TEXT,
                    person_id   TEXT,
                    created_by  TEXT,
                    created_at  DOUBLE PRECISION NOT NULL,
                    expires_at  DOUBLE PRECISION NOT NULL,
                    accepted_at DOUBLE PRECISION,
                    revoked_at  DOUBLE PRECISION
                )
            """)
            for col, pg_type in (("seq", "BIGINT"), ("prev_hash", "TEXT"), ("row_hash", "TEXT")):
                # The hash chain's columns (0.15); no-op on an upgraded DB.
                await conn.execute(f"ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS {col} {pg_type}")
            await conn.execute("CREATE INDEX IF NOT EXISTS audit_log_seq ON audit_log(seq)")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS tool_executions (
                    tool_call_id          TEXT,
                    tool_name             TEXT,
                    arguments             TEXT,
                    issued_by_action_id   TEXT,
                    resolved_by_action_id TEXT,
                    session_id            TEXT,
                    thread_id             TEXT,
                    latency_ms            INTEGER,
                    is_error              INTEGER,
                    timestamp             DOUBLE PRECISION
                )
            """)
            await conn.execute("""
                CREATE INDEX IF NOT EXISTS tool_executions_session_idx
                ON tool_executions (session_id) WHERE session_id IS NOT NULL
            """)
            await conn.execute(_GATEWAY_CALL_TABLE.format(real="DOUBLE PRECISION"))
            for index in _GATEWAY_CALL_INDEXES:
                await conn.execute(index)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS agent_events (
                    id            TEXT PRIMARY KEY,
                    session_id    TEXT NOT NULL,
                    agent_id      TEXT,
                    agent_type    TEXT,
                    event         TEXT NOT NULL,
                    outcome       TEXT,
                    tool_name     TEXT,
                    tool_use_id   TEXT,
                    tool_input    TEXT,
                    tool_response TEXT,
                    reason        TEXT,
                    duration_ms   INTEGER,
                    prompt_id     TEXT,
                    cwd           TEXT,
                    source        TEXT NOT NULL,
                    detail        TEXT,
                    timestamp     TIMESTAMPTZ NOT NULL,
                    parent_id     TEXT
                )
            """)
            await conn.execute("ALTER TABLE agent_events ADD COLUMN IF NOT EXISTS parent_id TEXT")
            await conn.execute("ALTER TABLE agent_events ADD COLUMN IF NOT EXISTS person_id TEXT")
            await conn.execute("""
                CREATE INDEX IF NOT EXISTS agent_events_session_idx
                ON agent_events (session_id, timestamp)
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS run_markers (
                    run_id   TEXT PRIMARY KEY,
                    ended_at DOUBLE PRECISION NOT NULL
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS run_signatures (
                    app_key   TEXT NOT NULL,
                    digest    TEXT NOT NULL,
                    run_id    TEXT NOT NULL,
                    iteration INTEGER,
                    last_seen DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (app_key, digest)
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS labels (
                    scope      TEXT NOT NULL,
                    ref_id     TEXT NOT NULL,
                    name       TEXT,
                    pinned     BOOLEAN DEFAULT FALSE,
                    project    TEXT,
                    icon       TEXT,
                    color      TEXT,
                    updated_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (scope, ref_id)
                )
            """)
            await conn.execute(
                "ALTER TABLE api_tokens ADD COLUMN IF NOT EXISTS budget_daily DOUBLE PRECISION")
            for col in ("allow_models", "deny_models", "allow_providers", "deny_providers", "entitlements", "person_id"):
                await conn.execute(f"ALTER TABLE api_tokens ADD COLUMN IF NOT EXISTS {col} TEXT")
            for col in ("tool_session", "person_id", "user_label"):
                await conn.execute(f"ALTER TABLE gateway_tool_calls ADD COLUMN IF NOT EXISTS {col} TEXT")
            await conn.execute(
                "ALTER TABLE labels ADD COLUMN IF NOT EXISTS budget_usd DOUBLE PRECISION")
            for col in ("icon", "color"):
                await conn.execute(f"ALTER TABLE labels ADD COLUMN IF NOT EXISTS {col} TEXT")
            await conn.execute("ALTER TABLE llm_calls ALTER COLUMN temperature TYPE DOUBLE PRECISION")
            await conn.execute("ALTER TABLE llm_calls ALTER COLUMN cost_usd TYPE DOUBLE PRECISION")
            for statement in _HISTORY_INDEXES:
                await conn.execute(statement)
            # Both active-active workers and elected tenant leaders use shared rate limits.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS rate_events(bucket TEXT NOT NULL, at_time TIMESTAMPTZ NOT NULL);
                CREATE INDEX IF NOT EXISTS rate_window ON rate_events(bucket);
                CREATE INDEX IF NOT EXISTS rate_expiry ON rate_events(at_time);
            """)
            if leader:
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS loop_checkpoints(
                        session_id TEXT PRIMARY KEY,
                        action_id TEXT REFERENCES llm_calls(action_id) ON DELETE CASCADE,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                        payload TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS loop_checkpoint_action ON loop_checkpoints(action_id);
                """)

    async def load_checkpoints(self, limit):
        return await self._pool.fetch(
            "SELECT session_id,payload FROM loop_checkpoints ORDER BY updated_at DESC LIMIT $1", limit)

    async def lift_checkpoint(self, session_id, payload):
        await self._pool.execute("UPDATE loop_checkpoints SET payload=$2 WHERE session_id=$1",
                                 session_id, payload)

    async def save(self, action_id, req, resp, *, session_id=None, user_id=None,
                   agent_name=None, app_id=None, parent_action_id=None,
                   environment="development", handoff_from=None, handoff_to=None,
                   status_code=200, error_detail=None, framework=None,
                   thread_id=None, step_index=None, turn_index=None,
                   prev_action_id=None, run_id=None, iteration=None,
                   loop_flags=None, team=None, checkpoint=None, billing=None, budget_estimate_usd=None,
                   person_id=None, user_label=None) -> None:
        async with self._pool.acquire() as conn, (
            conn.transaction() if checkpoint or billing else contextlib.nullcontext()
        ):
            await conn.execute(
                """
                INSERT INTO llm_calls
                    (action_id, session_id, timestamp, model_id, provider,
                     messages, tools, content, tool_calls, stop_reason,
                     tokens_in, tokens_out, latency_ms,
                     user_id, agent_name, app_id, parent_action_id, environment,
                     system_prompt, temperature, max_tokens,
                     tool_results, cost_usd, handoff_from, handoff_to,
                     status_code, error_detail,
                     cache_read_tokens, cache_write_tokens, thinking, framework,
                     thread_id, step_index, turn_index, prev_action_id,
                     run_id, iteration, loop_flags, team, cache_write_1h_tokens, reasoning_tokens, pricing_evidence, budget_estimate_usd,
                     person_id, user_label)
                VALUES
                    ($1,$2,to_timestamp($3),$4,$5,
                     $6::jsonb,$7::jsonb,$8,$9::jsonb,$10,
                     $11,$12,$13,
                     $14,$15,$16,$17,$18,
                     $19,$20,$21,
                     $22::jsonb,$23,$24,$25,
                     $26,$27,
                     $28,$29,$30,$31,
                     $32,$33,$34,$35,
                     $36,$37,$38,$39,$40,$41,$42,$43,$44,$45)
                """,
                action_id,
                session_id,
                req.timestamp, req.model_id, req.provider,
                json.dumps(req.messages),
                json.dumps(req.tools) if req.tools is not None else None,
                resp.content,
                json.dumps(resp.tool_calls) if resp.tool_calls is not None else None,
                resp.stop_reason, resp.tokens_in, resp.tokens_out, round(resp.latency_ms),
                user_id, agent_name, app_id, parent_action_id, environment,
                req.system_prompt, req.temperature, req.max_tokens,
                json.dumps(req.tool_results) if req.tool_results is not None else None,
                resp.cost_usd, handoff_from, handoff_to,
                status_code, error_detail,
                resp.cache_read_tokens, resp.cache_write_tokens, resp.thinking,
                framework,
                thread_id, step_index, turn_index, prev_action_id,
                run_id, iteration, loop_flags, team,
                resp.cache_write_1h_tokens, resp.reasoning_tokens,
                json.dumps(price_evidence(req, resp), separators=(",", ":")), budget_estimate_usd, person_id, user_label,
            )
            if billing:
                await conn.execute(dataset_store._sql(platform_admin.METER), *billing)
            if checkpoint:
                await conn.execute("""
                    INSERT INTO loop_checkpoints(session_id,action_id,payload) VALUES ($1,$2,$3)
                    ON CONFLICT(session_id) DO UPDATE SET action_id=EXCLUDED.action_id,
                        payload=EXCLUDED.payload, updated_at=clock_timestamp()
                """, session_id, action_id, checkpoint)

    async def history(self, request: History):
        columns = _RUN_AGGREGATE_COLUMNS_PG if request.kind == "run" else _SESSION_COLUMNS
        sql, args = history_sql(request, columns, pg=True)
        async with self._pool.acquire() as conn:
            return _history_page(await conn.fetch(sql, *args), request, pg=True)

    async def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {_RUN_AGGREGATE_COLUMNS_PG}
                FROM llm_calls
                WHERE run_id IN (
                    SELECT run_id FROM llm_calls WHERE run_id IS NOT NULL
                    GROUP BY run_id
                    HAVING run_id NOT LIKE 'auto-run-%' OR MAX(iteration) >= 2 OR COUNT(*) >= 5
                    ORDER BY MAX(timestamp) DESC, run_id DESC LIMIT $1
                )
                GROUP BY run_id
                ORDER BY last_call_at DESC, run_id DESC
                """,
                limit,
            )
        return [_pg_run_row(r) for r in rows]

    async def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {_RUN_AGGREGATE_COLUMNS_PG}
                FROM llm_calls
                WHERE run_id = $1
                GROUP BY run_id
                """,
                run_id,
            )
        return _pg_run_row(row) if row else None

    async def get_run_iterations(self, run_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {_ITERATION_AGGREGATE_COLUMNS}
                FROM llm_calls
                WHERE run_id = $1
                GROUP BY iteration
                ORDER BY iteration ASC
                """,
                run_id,
            )
        return [_iteration_row(_pg_plain(r)) for r in rows]

    async def get_flagged_calls(self, run_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_FLAGGED_CALL_COLUMNS} FROM llm_calls "
                "WHERE run_id = $1 AND loop_flags IS NOT NULL ORDER BY timestamp ASC",
                run_id,
            )
        return [_flagged_row(_pg_plain(r)) for r in rows]

    async def save_tool_executions(self, executions: list[dict[str, Any]]) -> None:
        if not executions:
            return
        async with self._pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO tool_executions
                    (tool_call_id, tool_name, arguments, issued_by_action_id,
                     resolved_by_action_id, session_id, thread_id,
                     latency_ms, is_error, timestamp)
                SELECT $1,$2,$3,$4,$5,$6,$7,$8,$9,$10
                WHERE ($4::text IS NULL OR EXISTS (SELECT 1 FROM llm_calls WHERE action_id = $4))
                  AND ($5::text IS NULL OR EXISTS (SELECT 1 FROM llm_calls WHERE action_id = $5))
                """,
                [
                    (
                        e.get("tool_call_id"), e.get("tool_name"),
                        _as_json_text(e.get("arguments")),
                        e.get("issued_by_action_id"), e.get("resolved_by_action_id"),
                        e.get("session_id"), e.get("thread_id"),
                        e.get("latency_ms"),
                        None if e.get("is_error") is None else int(bool(e.get("is_error"))),
                        e.get("timestamp"),
                    )
                    for e in executions
                ],
            )

    async def get_tool_executions(self, session_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM tool_executions WHERE session_id = $1 ORDER BY timestamp ASC",
                session_id,
            )
        return [_pg_plain(r) for r in rows]

    async def save_gateway_call(self, row: dict[str, Any]) -> None:
        marks = ",".join(f"${n}" for n in range(1, len(_GATEWAY_CALL_COLUMNS) + 1))
        async with self._pool.acquire() as conn:
            await conn.execute(
                f"INSERT INTO gateway_tool_calls ({', '.join(_GATEWAY_CALL_COLUMNS)}) VALUES ({marks})",
                *_gateway_call_tuple(row))

    async def finish_gateway_call(self, call_id, *, outcome, reason, result, latency_ms, truncated) -> int:
        async with self._pool.acquire() as conn:
            done = await conn.execute(
                "UPDATE gateway_tool_calls SET outcome = $1, reason = $2, result = $3, latency_ms = $4, "
                "truncated = GREATEST(truncated, $5) WHERE id = $6",
                outcome, reason, None if result is None else json.dumps(result, ensure_ascii=False),
                latency_ms, int(bool(truncated)), call_id)
        return int(done.split()[-1])  # "UPDATE N"

    async def get_gateway_calls(self, session_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM gateway_tool_calls WHERE session_id = $1 ORDER BY timestamp ASC, id ASC",
                session_id)
        return [_gateway_call_row(_pg_plain(r)) for r in rows]

    async def search_gateway_calls(self, query, limit=50, *, before=None):
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(_gateway_search_sql(pg=True, paged=before is not None),
                                    f"%{query}%", limit, *(before or ()))
        return [_gateway_call_row(_pg_plain(r)) for r in rows]

    async def get(self, action_id: str) -> Optional[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM llm_calls WHERE action_id = $1", action_id
            )
        return _pg_row(row) if row else None

    async def get_session(self, session_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM llm_calls WHERE session_id = $1 ORDER BY timestamp ASC",
                session_id,
            )
        return [_pg_row(r) for r in rows]

    async def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {_SESSION_COLUMNS}
                FROM llm_calls
                WHERE session_id IN (
                    SELECT session_id FROM llm_calls WHERE session_id IS NOT NULL
                    GROUP BY session_id
                    ORDER BY MAX(timestamp) DESC, session_id DESC LIMIT $1
                )
                GROUP BY session_id
                ORDER BY last_call_at DESC, session_id DESC
                """,
                limit,
            )
        return [_pg_session_row(r) for r in rows]

    async def list_event_only_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT e.session_id::text,
                       COUNT(*)         AS event_count,
                       MIN(e.timestamp) AS started_at,
                       MAX(e.timestamp) AS last_call_at,
                       MAX(e.source)    AS source
                FROM agent_events e
                WHERE NOT EXISTS (SELECT 1 FROM llm_calls c WHERE c.session_id = e.session_id)
                GROUP BY e.session_id
                ORDER BY last_call_at DESC
                LIMIT $1
                """,
                limit,
            )
        return [_event_only_session_row(_pg_plain(r)) for r in rows]

    async def search(self, query: str, limit: int = 50, *, filters=None, projects=None):
        sql, params = _search_sql(query, limit, pg=True, filters=filters or {}, projects=projects)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [_pg_row(r) for r in rows]

    async def get_session_cost(self, session_id: str) -> float:
        async with self._pool.acquire() as conn:
            val = await conn.fetchval(
                f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE session_id = $1 AND status_code = 200",
                session_id,
            )
        return float(val or 0)

    async def get_agent_cost(self, agent_name: str, since_ts: float) -> float:
        import datetime as _dt
        since = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)
        async with self._pool.acquire() as conn:
            val = await conn.fetchval(
                f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE agent_name = $1 AND timestamp >= $2 AND status_code = 200",
                agent_name, since,
            )
        return float(val or 0)

    async def get_user_cost(self, user_id: str, since_ts: float) -> float:
        import datetime as _dt
        since = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)
        async with self._pool.acquire() as conn:
            val = await conn.fetchval(
                f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE user_id = $1 AND timestamp >= $2 AND status_code = 200",
                user_id, since,
            )
        return float(val or 0)

    async def get_team_cost(self, team: str, since_ts: float) -> float:
        import datetime as _dt
        since = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)
        async with self._pool.acquire() as conn:
            val = await conn.fetchval(
                f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE team = $1 AND timestamp >= $2 AND status_code = 200",
                team, since,
            )
        return float(val or 0)

    async def get_team_budgets(self) -> dict[str, float]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT name, MIN(budget_daily) AS budget FROM api_tokens "
                "WHERE role = 'ingest' AND revoked_at IS NULL AND budget_daily IS NOT NULL "
                "GROUP BY name",
            )
        return {r["name"]: float(r["budget"]) for r in rows}

    async def get_team_costs(self, teams: list[str], since_ts: float) -> dict[str, float]:
        since = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT team, SUM({BUDGET_COST}) AS spent FROM llm_calls "
                "WHERE timestamp >= $1 AND status_code = 200 "
                "AND team = ANY($2::text[]) GROUP BY team", since, teams)
        return {r["team"]: float(r["spent"] or 0) for r in rows}

    async def get_token_rows(self, scope: str, value: str) -> list[dict[str, Any]]:
        if scope not in ("session_id", "run_id", "action_id"):
            raise ValueError(f"invalid what-if scope: {scope!r}")
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT model_id, provider, tokens_in, tokens_out,
                       cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, cost_usd, status_code, error_detail
                FROM llm_calls WHERE {scope} = $1
                """,
                value,
            )
        return [_pg_plain(r) for r in rows]

    async def hidden_groups(self, kind, refs, projects):
        query = hidden_members(kind, "= ANY($1::text[])", "= ANY($2::text[])")
        rows = await self._pool.fetch(f"SELECT DISTINCT * FROM ({query}) denied", refs, list(projects))
        return {row[0] for row in rows}

    async def iter_report_sessions(self, since_ts: float, *, totals: bool,
                                   session_ids: Optional[list[str]] = None, projects=None) -> AsyncIterator[dict]:
        since = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)
        query = _report_sessions_sql(pg=True, totals=totals, scoped=session_ids is not None,
                                     projects=projects)
        args = (since,) if session_ids is None else (since, session_ids)
        if projects is not None:
            args += (list(projects),)
        async with self._pool.acquire() as conn, conn.transaction():
            async for row in conn.cursor(query, *args, prefetch=512):
                yield _pg_plain(row)

    async def reprice_unpriced(self, price) -> int:
        async with self._pool.acquire() as conn:
            updates = _repriced_calls(await conn.fetch(_UNPRICED_CALLS), price)
            if updates:
                await conn.executemany(
                    "UPDATE llm_calls SET cost_usd = $1, pricing_evidence = $2 "
                    "WHERE action_id = $3 AND cost_usd IS NULL", updates)
        return len(updates)

    async def get_run_calls(self, run_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM llm_calls WHERE run_id = $1 ORDER BY timestamp ASC",
                run_id)
        return [_pg_row(r) for r in rows]

    async def start_replays(self, jobs, calls):
        await self._pool.executemany(
            _REPLAY_INSERT + "($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)",
            [row for job in jobs for row in _replay_rows(job, calls)])

    async def record_replay(self, job_id, position, step):
        await self._pool.execute(
            "UPDATE replay_steps SET status = $1, replay_action_id = $2 "
            "WHERE job_id = $3 AND position_in_job = $4",
            step["status"], step.get("replay_action_id"), job_id, position)

    async def list_replays(self, **filters):
        sql, params = _replay_list(filters, pg=True)
        return [dict(r) for r in await self._pool.fetch(sql, *params)]

    async def replay_steps(self, job_id):
        return [dict(r) for r in await self._pool.fetch(
            _REPLAY_DETAIL + "$1 ORDER BY position_in_job", job_id)]

    async def set_label(self, scope, ref_id, name=None, pinned=None, project=None,
                        budget_usd=None, icon=None, color=None):
        import time as _time
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT name, pinned, project, budget_usd, icon, color FROM labels "
                "WHERE scope = $1 AND ref_id = $2",
                scope, ref_id)
            prev = _pg_plain(row) if row else {}
            merged = {
                "name": prev.get("name") if name is None else (name or None),
                "pinned": bool(prev.get("pinned")) if pinned is None else bool(pinned),
                "project": prev.get("project") if project is None else (project or None),
                "budget_usd": (prev.get("budget_usd") if budget_usd is None
                               else (float(budget_usd) or None)),
                "icon": prev.get("icon") if icon is None else (icon or None),
                "color": prev.get("color") if color is None else (color or None),
            }
            await conn.execute(
                "INSERT INTO labels (scope, ref_id, name, pinned, project, budget_usd, "
                "icon, color, updated_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) "
                "ON CONFLICT (scope, ref_id) DO UPDATE SET name=EXCLUDED.name, "
                "pinned=EXCLUDED.pinned, project=EXCLUDED.project, "
                "budget_usd=EXCLUDED.budget_usd, icon=EXCLUDED.icon, "
                "color=EXCLUDED.color, updated_at=EXCLUDED.updated_at",
                scope, ref_id, merged["name"], merged["pinned"], merged["project"],
                merged["budget_usd"], merged["icon"], merged["color"], _time.time(),
            )
        return {"scope": scope, "ref_id": ref_id, **merged}

    async def get_labels(self, scope: str) -> dict[str, dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ref_id, name, pinned, project, budget_usd, icon, color, updated_at "
                "FROM labels WHERE scope = $1", scope)
        return {r["ref_id"]: {"name": r["name"], "pinned": bool(r["pinned"]),
                              "project": r["project"],
                              "budget_usd": r["budget_usd"],
                              "icon": r["icon"], "color": r["color"],
                              "updated_at": r["updated_at"]} for r in rows}

    async def delete_label(self, scope: str, ref_id: str) -> int:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM labels WHERE scope = $1 AND ref_id = $2", scope, ref_id)
        return int(result.split()[-1])

    async def get_unattributed_calls(self, limit=500, after=None) -> list[dict[str, Any]]:
        where = "(framework IS NULL OR agent_name IS NULL)"
        params: list = [limit]
        if after is not None:
            where += (" AND (timestamp > $2 OR (timestamp = $2 AND action_id > $3))")
            ts = after[0]
            if isinstance(ts, str):
                ts = _dt.datetime.fromisoformat(ts)
            elif isinstance(ts, (int, float)):
                ts = _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
            params += [ts, after[1]]
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT action_id, timestamp, system_prompt, messages FROM llm_calls"
                f" WHERE {where} ORDER BY timestamp ASC, action_id ASC LIMIT $1",
                *params)
        out = []
        for r in rows:
            d = _pg_plain(r)
            if isinstance(d.get("messages"), str):
                with contextlib.suppress(Exception):
                    d["messages"] = json.loads(d["messages"])
            out.append(with_system_prompt(d))
        return out

    async def update_attribution(self, action_id, framework, agent_name) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE llm_calls SET framework = COALESCE(framework, $1),"
                " agent_name = COALESCE(agent_name, $2) WHERE action_id = $3",
                framework, agent_name, action_id)

    async def list_projects(self) -> list[str]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT project AS p FROM labels WHERE project IS NOT NULL "
                "UNION SELECT DISTINCT ref_id AS p FROM labels WHERE scope = 'project' "
                "ORDER BY p")
        return [r["p"] for r in rows]

    async def project_assignments(self) -> dict[str, dict[str, str]]:
        assigned = {"session": {}, "run": {}}
        async with self._pool.acquire() as conn, conn.transaction():
            async for kind, ref, project in conn.cursor(_PROJECT_ASSIGNMENTS, prefetch=512):
                assigned[kind][ref] = project
        return assigned

    async def get_project_rules(self) -> dict[str, str]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ref_id, name FROM labels WHERE scope = 'project' AND name IS NOT NULL "
                "ORDER BY updated_at, ref_id")
        return {r["name"]: r["ref_id"] for r in rows}

    async def rename_project(self, old: str, new: str) -> int:
        async with self._pool.acquire() as conn:
            res = await conn.execute(
                "UPDATE labels SET project = $1 WHERE project = $2", new, old)
            await conn.execute(
                "DELETE FROM labels WHERE scope = 'project' AND ref_id = $1", new)
            await conn.execute(
                "UPDATE labels SET ref_id = $1 WHERE scope = 'project' AND ref_id = $2",
                new, old)
        return int(res.split()[-1] or 0)

    async def unfile_project(self, name: str) -> int:
        async with self._pool.acquire() as conn:
            res = await conn.execute(
                "UPDATE labels SET project = NULL WHERE project = $1", name)
            await conn.execute(
                "DELETE FROM labels WHERE scope = 'project' AND ref_id = $1", name)
        return int(res.split()[-1] or 0)

    async def mark_run_ended(self, run_id: str, ended_at: float) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO run_markers (run_id, ended_at) VALUES ($1, $2) "
                "ON CONFLICT (run_id) DO UPDATE SET ended_at = EXCLUDED.ended_at",
                run_id, ended_at,
            )

    async def get_run_signatures(self, min_last_seen: float) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT app_key, digest, run_id, iteration, last_seen "
                "FROM run_signatures WHERE last_seen >= $1",
                min_last_seen,
            )
        return [dict(r) for r in rows]

    async def upsert_run_signature(self, app_key: str, digest: str, run_id: str,
                                   iteration: Optional[int], last_seen: float) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO run_signatures (app_key, digest, run_id, iteration, last_seen) "
                "VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (app_key, digest) DO UPDATE SET "
                "run_id = EXCLUDED.run_id, iteration = EXCLUDED.iteration, "
                "last_seen = EXCLUDED.last_seen",
                app_key, digest, run_id, iteration, last_seen,
            )

    async def get_run_recent_cost(self, run_id: str, since_ts: float) -> float:
        import datetime as _dt
        since = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)
        async with self._pool.acquire() as conn:
            val = await conn.fetchval(
                f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls "
                "WHERE run_id = $1 AND timestamp >= $2",
                run_id, since)
        return float(val or 0)

    async def get_run_end_markers(self, run_ids: list[str]) -> dict[str, float]:
        if not run_ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT run_id, ended_at FROM run_markers WHERE run_id = ANY($1::text[])",
                run_ids,
            )
        return {r["run_id"]: r["ended_at"] for r in rows}

    async def get_period_cost(self, since_ts: float) -> float:
        import datetime as _dt
        since = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)
        async with self._pool.acquire() as conn:
            val = await conn.fetchval(
                f"SELECT COALESCE(SUM({BUDGET_COST}), 0) FROM llm_calls WHERE timestamp >= $1 AND status_code = 200",
                since,
            )
        return float(val or 0)

    async def get_estimated_cost(self, since_ts: float, kind: Optional[str] = None,
                                 ref: Optional[str] = None) -> float:
        import datetime as _dt
        where, args = "", [_dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)]
        if kind is not None:
            where = f" AND {governance_store._COLUMNS[kind]} = $2"
            args.append(ref)
        async with self._pool.acquire() as conn:
            val = await conn.fetchval(
                "SELECT COALESCE(SUM(budget_estimate_usd), 0) FROM llm_calls "
                f"WHERE cost_usd IS NULL AND status_code = 200 AND timestamp >= $1{where}", *args)
        return float(val or 0)

    async def get_report_aggregates(self, since_ts: float,
                                    tz_offset_minutes: int = 0,
                                    session_ids: Optional[list[str]] = None, *,
                                    models_only: bool = False) -> dict[str, list[dict[str, Any]]]:
        result = {"daily": [], "models": [], "agents": [], "teams": []}
        if session_ids == []:
            return result
        queries = _report_queries(pg=True, scoped=session_ids is not None,
                                  tz_offset_minutes=tz_offset_minutes, models_only=models_only)
        since = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc)
        args = (since,) if session_ids is None else (since, session_ids)
        async with self._pool.acquire() as conn:
            for key, query in queries.items():
                result[key] = [_report_row(_pg_plain(r)) for r in await conn.fetch(query, *args)]
        return result

    async def session_filing_keys(self) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            return [_pg_plain(r) for r in await conn.fetch(_SESSION_FILING_KEYS)]

    async def _delete_records(self, target: str | list[str], *, user: bool) -> dict[str, int]:
        return await self._atomic_delete(_record_deletes(user=user, pg=True), target)

    async def _atomic_delete(self, statements: dict[str, str], target) -> dict[str, int]:
        counts = {}
        async with self._pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
            for key, sql in statements.items():
                result = await conn.execute(sql, target)
                counts[key] = int(result.split()[-1])  # "DELETE N"
        return counts

    async def save_agent_events(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        async with self._pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO agent_events
                    (id, session_id, agent_id, agent_type, event, outcome, tool_name, tool_use_id,
                     tool_input, tool_response, reason, duration_ms, prompt_id, cwd, source, detail, timestamp,
                     parent_id, person_id)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,to_timestamp($17),$18,$19)
                ON CONFLICT (id) DO NOTHING
                """,
                [_agent_event_tuple(e) for e in events],
            )

    async def get_agent_events(self, session_id: str, limit: int = 2000) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM agent_events WHERE session_id = $1 ORDER BY timestamp ASC LIMIT $2",
                session_id, limit)
        return [_agent_event_row(_pg_plain(dict(r))) for r in rows]

    async def count_agent_events(self, session_ids: list[str]) -> dict[str, int]:
        if not session_ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT session_id, COUNT(*) AS n FROM agent_events WHERE session_id = ANY($1::text[]) GROUP BY session_id",
                session_ids)
        return {r["session_id"]: int(r["n"]) for r in rows}

    async def ping(self) -> None:
        async with self._pool.acquire() as conn:
            await conn.fetchval("SELECT 1 FROM llm_calls LIMIT 1")

    async def create_token(self, token_id, name, token_hash, role, created_at, expires_at,
                           budget_daily=None, policy=None, entitlements=None, person_id=None) -> None:
        lists = _policy_columns(policy)
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO api_tokens (token_id, name, token_hash, role, created_at, expires_at, "
                "budget_daily, allow_models, deny_models, allow_providers, deny_providers, entitlements, person_id) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)",
                token_id, name, token_hash, role, created_at, expires_at, budget_daily, *lists, entitlements, person_id,
            )

    async def get_token_by_hash(self, token_hash: str) -> Optional[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                _OWNED_TOKEN + "WHERE t.token_hash = $1", token_hash
            )
        return _pg_plain(row) if row else None

    async def list_tokens(self) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                _OWNED_TOKEN + "ORDER BY t.created_at DESC"
            )
        return [_listed_token(_pg_plain(r)) for r in rows]

    async def revoke_token(self, token_id: str, revoked_at: float) -> int:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE api_tokens SET revoked_at = $1 WHERE token_id = $2 AND revoked_at IS NULL",
                revoked_at, token_id,
            )
        return int(result.split()[-1])  # "UPDATE N"

    async def purge_older_than(self, cutoff_ts: float) -> int:
        counts = await self._atomic_delete(_retention_deletes(pg=True), cutoff_ts)
        return counts["calls_deleted"]

    async def upsert_person(self, issuer, subject, *, email, name, role, groups, projects, now):
        scope = json.dumps(list(projects)) if projects is not None else None
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM people WHERE issuer = $1 AND subject = $2", issuer, subject)
            person_id = row["id"] if row else str(uuid.uuid4())
            await conn.execute(
                "INSERT INTO people (id, issuer, subject, email, name, role, groups, projects, "
                "created_at, last_login_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) "
                "ON CONFLICT (issuer, subject) DO UPDATE SET email=EXCLUDED.email, "
                "name=EXCLUDED.name, role=EXCLUDED.role, groups=EXCLUDED.groups, "
                "projects=EXCLUDED.projects, last_login_at=EXCLUDED.last_login_at",
                person_id, issuer, subject, email, name, role, json.dumps(list(groups)), scope,
                now, now)
        return await self.get_person(person_id)

    async def get_person(self, person_id: str) -> Optional[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM people WHERE id = $1", person_id)
        return _person_row(_pg_plain(row)) if row else None

    async def list_people(self) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT p.*, (SELECT COUNT(*) FROM signins s WHERE s.person_id = p.id "
                "AND s.revoked_at IS NULL AND s.expires_at > $1) AS active_signins "
                "FROM people p ORDER BY last_login_at DESC", time.time())
        return [_person_row(_pg_plain(r)) for r in rows]

    async def create_signin(self, signin_id, person_id, *, now, expires_at, client) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO signins (id, person_id, created_at, last_seen_at, expires_at, client) "
                "VALUES ($1,$2,$3,$4,$5,$6)", signin_id, person_id, now, now, expires_at, client)

    async def get_signin(self, signin_id: str) -> Optional[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT s.id, s.person_id, s.created_at, s.last_seen_at, s.expires_at, s.client, "
                "p.role, p.email, p.name, p.projects, p.issuer FROM signins s JOIN people p ON p.id = s.person_id "
                "WHERE s.id = $1 AND s.revoked_at IS NULL AND p.removed_at IS NULL", signin_id)
        return _signin_scope(_pg_plain(row)) if row else None

    async def touch_signin(self, signin_id: str, now: float) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute("UPDATE signins SET last_seen_at = $1 WHERE id = $2", now, signin_id)

    async def revoke_signin(self, signin_id: str, now: float) -> int:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE signins SET revoked_at = $1 WHERE id = $2 AND revoked_at IS NULL",
                now, signin_id)
        return int(result.split()[-1])

    async def _change(self, query: str, args: list) -> int:
        async with self._pool.acquire() as conn:
            return int((await conn.execute(dataset_store._sql(query), *args)).split()[-1])

    async def remove_person(self, person_id: str, now: float) -> dict[str, int]:
        async with self._pool.acquire() as conn, conn.transaction():
            return {key: int((await conn.execute(sql, person_id)).split()[-1])
                    for key, sql in _leaving(now, pg=True).items()}

    async def restore_person(self, person_id: str) -> int:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE people SET removed_at = NULL WHERE id = $1 AND removed_at IS NOT NULL", person_id)
        return int(result.split()[-1])

    async def revoke_signins_for(self, person_id: str, now: float) -> int:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE signins SET revoked_at = $1 WHERE person_id = $2 AND revoked_at IS NULL",
                now, person_id)
        return int(result.split()[-1])

    async def add_notification(self, row: dict[str, Any]) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO notifications (id, timestamp, type, target_kind, target_id, "
                "summary, format, status, attempts, delivered_at, error, key) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)",
                row["id"], row["timestamp"], row["type"], row.get("target_kind"),
                row.get("target_id"), row.get("summary"), row.get("format"), row["status"],
                row.get("attempts", 0), row.get("delivered_at"), row.get("error"), row.get("key"),
            )

    async def update_notification(self, notification_id, *, status, attempts,
                                  delivered_at, error) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE notifications SET status = $1, attempts = $2, delivered_at = $3, "
                "error = $4 WHERE id = $5",
                status, attempts, delivered_at, error, notification_id,
            )

    async def list_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM notifications ORDER BY timestamp DESC LIMIT $1", int(limit))
        return [_notification_row(_pg_plain(r)) for r in rows]

    async def notified_targets(self, types: tuple[str, ...]) -> set[str]:
        if not types:
            return set()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT target_id FROM notifications WHERE type = ANY($1::text[]) "
                "AND target_id IS NOT NULL", list(types))
        return {r["target_id"] for r in rows}

    async def list_audit(self, limit: int = 100, *, action: Optional[str] = None,
                         actor: Optional[str] = None, target: Optional[str] = None,
                         since: Optional[float] = None, until: Optional[float] = None,
                         before_seq: Optional[int] = None) -> list[dict[str, Any]]:
        where, params = _audit_filters(action, actor, target, since, until, before_seq, "$")
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM audit_log{where} ORDER BY timestamp DESC, seq DESC "
                f"LIMIT ${len(params) + 1}",
                *params, limit,
            )
        out = []
        for r in rows:
            d = _pg_plain(r)
            d["timestamp"] = _unix_to_iso(d["timestamp"])
            out.append(d)
        return out

    async def audit_rows_ascending(self) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM audit_log WHERE seq IS NOT NULL ORDER BY seq ASC"
            )
        return [_pg_plain(r) for r in rows]

    async def count_pre_chain_audit(self) -> int:
        async with self._pool.acquire() as conn:
            return int(await conn.fetchval(
                "SELECT COUNT(*) FROM audit_log WHERE seq IS NULL") or 0)

    async def close(self) -> None:
        await self._pool.close()


def _pg_plain(row) -> dict[str, Any]:
    """One contract for every Postgres row: the same plain Python types the
    SQLite backend returns. Decimal becomes float, UUID becomes str,
    datetime becomes an ISO string. Every fetch goes through this, so the
    two backends cannot drift apart at the API surface."""
    d = dict(row)
    for k, v in d.items():
        if isinstance(v, _decimal.Decimal):
            d[k] = float(v)
        elif isinstance(v, uuid.UUID):
            d[k] = str(v)
        elif isinstance(v, _dt.datetime):
            d[k] = v.isoformat()
        # Costs are written rounded to 8 decimals (compute_cost's contract);
        # guarantee the same on the way out. This also erases the float4
        # noise on rows written before the DOUBLE PRECISION migration.
        if k.endswith("cost_usd") and isinstance(d[k], float):
            d[k] = round(d[k], 8)
    return d


def _pg_row(row) -> dict[str, Any]:
    d = _pg_plain(row)
    # asyncpg hands JSONB back as text; SQLite's shaper parses its JSON
    # columns, so parse here too or the API shape depends on the backend.
    for field in ("messages", "tools", "tool_calls", "tool_results", "pricing_evidence"):
        if isinstance(d.get(field), str):
            d[field] = json.loads(d[field])
    if d.get("cost_usd") is None and (d.get("error_detail") or "").startswith("blocked:"):
        d["cost_usd"] = 0.0  # local refusals before explicit zero-cost storage
    return with_system_prompt(d)


def _pg_session_row(row) -> dict[str, Any]:
    return _pg_plain(row)


def _pg_run_row(row) -> dict[str, Any]:
    d = _pg_plain(row)
    d["total_cost_usd"] = float(d.get("total_cost_usd") or 0)
    return d
