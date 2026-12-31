"""History selection shared by SQLite and Postgres.

Select and count lightweight keys first. The page, totals, permissions and
aggregates all use one database snapshot, even while new calls are arriving.
"""

import base64
import json
import math
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Cursor:
    timestamp: float
    ref: str
    position: int

    def encode(self, kind: str) -> str:
        data = json.dumps([kind, self.timestamp, self.ref, self.position],
                          ensure_ascii=False, separators=(",", ":"))
        return base64.urlsafe_b64encode(data.encode()).decode()

    @classmethod
    def decode(cls, token: str, kind: str) -> "Cursor":
        try:
            data = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
            source, ts, ref, pos = data
            if (source == kind and type(ts) in (int, float) and math.isfinite(ts)
                    and abs(ts) < 1e12 and isinstance(ref, str) and "\0" not in ref
                    and type(pos) is int and 0 <= pos < 2**63):
                ref.encode()
                return cls(float(ts), ref, pos)
        except (ValueError, TypeError, OverflowError, RecursionError):
            pass
        raise ValueError("invalid history cursor")


@dataclass
class History:
    kind: str
    filters: dict[str, str]
    projects: Optional[list[str]]
    limit: int
    offset: int
    cursor: Optional[Cursor]
    since: Optional[float]
    until: Optional[float]
    inactive_before: float

    @property
    def agents(self):
        return (self.kind == "session" and self.filters.get("palette") == "1"
                and not self.cursor and not self.offset)


def _filing(kind, alias):
    """Same precedence as _Scope.project_of, evaluated in the query."""
    own = "l.project"
    bound = f"""(SELECT b.ref_id FROM labels b WHERE b.scope = 'project'
                 AND b.name = {alias}.app_id
                 ORDER BY b.updated_at DESC, b.ref_id DESC LIMIT 1)"""
    inherited = (f""", (SELECT r.project FROM labels r WHERE r.scope = 'run'
                        AND r.ref_id = {alias}.run_id)""" if kind == "session" else "")
    return f"COALESCE({own}, {bound}{inherited})"


def mine(person):
    """A person's own work, written the way it stands among the projects they may see."""
    return f"('person:' || {person})"


# One person's group, or nobody's: a group two people wrote in belongs to neither.
ONE_PERSON = "CASE WHEN COUNT(DISTINCT COALESCE(person_id, '')) = 1 THEN MAX(person_id) END"


def hidden_members(kind: str, refs: str, allowed: str) -> str:
    """Parent IDs containing at least one inaccessible call. A single
    MAX(app_id) or MAX(run_id) is not evidence of access to every member.
    An explicit session filing covers all of that session's calls.
    `allowed` is used twice, so its parameter must be a numbered one."""
    field = "run_id" if kind == "run" else "session_id"
    return f"""SELECT m.{field} FROM llm_calls m
        LEFT JOIN labels l ON l.scope = CASE WHEN NULLIF(m.session_id, '') IS NULL
                                            THEN 'run' ELSE 'session' END
                          AND l.ref_id = COALESCE(NULLIF(m.session_id, ''), m.run_id)
        WHERE m.{field} {refs} AND ({_filing('session', 'm')} {allowed}) IS NOT TRUE
          AND ({mine('m.person_id')} {allowed}) IS NOT TRUE"""


def history_sql(request: History, columns: str, *, pg: bool) -> tuple[str, list]:
    """All external values are bound parameters, including lists of projects."""
    args = []

    def bind(value):
        args.append(value)
        return ("$" if pg else "?") + str(len(args))

    def timestamp(value):
        param = bind(value)
        return f"to_timestamp({param})" if pg else param

    def epoch(field):
        return f"EXTRACT(EPOCH FROM {field})::double precision" if pg else field

    run = request.kind == "run"
    kind = "run" if run else "session"
    key = kind + "_id"
    q = request.filters
    palette = q.get("palette") == "1"
    project = q.get("project", "")
    by_run = not palette and project.startswith("run:")
    by_star = not palette and project == "__starred__"
    filing = request.projects is not None or (project and not by_star and not by_run)
    status = q.get("status") if run else None
    fields = {}
    event_fields = {}
    tests = []

    def match(needle, *expressions):
        if not needle:
            return
        param = bind(needle.lower() if pg else needle.casefold())
        fn, fold = ("strpos", "lower") if pg else ("instr", "casefold")
        tests.append("(" + " OR ".join(
            f"{fn}({fold}({field}), {param}) > 0" for field in expressions) + ")")

    if filing:
        fields["app_id"] = "MAX(app_id)"
    if request.projects is not None:
        fields["person_id"] = event_fields["person_id"] = ONE_PERSON
    if not run and (filing or by_run or q.get("run_id") or palette):
        fields["run_id"] = "MAX(run_id)"
    if not run and (q.get("q") or palette):
        fields["agent_name"] = "MAX(agent_name)"
        event_fields["agent_name"] = """CASE WHEN MAX(source) IN ('hook','transcript','otel')
                                         THEN 'claude-code' END"""
    if q.get("model"):
        fields["model"] = (("STRING_AGG(DISTINCT model_id, ',')" if pg
                            else "GROUP_CONCAT(DISTINCT model_id)") if run else "MAX(model_id)")
        match(q["model"], "g.model")

    if request.since is not None:
        tests.append(f"g.last_at >= {timestamp(request.since)}")
    if request.until is not None:
        tests.append(f"g.last_at <= {timestamp(request.until)}")
    if request.projects is not None:
        allowed = (f"= ANY({bind(list(request.projects))}::text[])" if pg else
                   f"IN (SELECT value FROM json_each({bind(json.dumps(list(request.projects)))}))")
        tests.append(f"({_filing(kind, 'g')} {allowed} OR {mine('g.person_id')} {allowed})")
        visible = f"NOT EXISTS ({hidden_members(kind, '= g.ref', allowed)})"
        tests.append(visible if run else f"(l.project {allowed} OR {visible})")
    if by_star:
        tests.append("l.pinned")
    elif by_run:
        tests.append(("g.ref" if run else "g.run_id") + " = " + bind(project[4:]))
    elif project and not palette:
        tests.append(f"{_filing(kind, 'g')} = {bind(project)}")
    elif project:
        match(project, _filing(kind, "g"))
    if not run and q.get("run_id"):
        tests.append(f"g.run_id = {bind(q['run_id'])}")

    search = ["g.ref", "l.name"]
    if not run:
        search.append("g.agent_name")
    if palette:
        if run:
            search.append(_filing(kind, "g"))
            if q.get("q"):
                fields["app_id"] = "MAX(app_id)"
            if any(q.get(k) for k in ("agent", "session", "trace")):
                tests.append("1 = 0")
            match(q.get("run"), "g.ref", "l.name")
        else:
            search.append("g.run_id")
            match(q.get("agent"), "g.agent_name")
            match(q.get("run"), "g.run_id")
            for key_filter in ("session", "trace"):
                match(q.get(key_filter), "g.ref", "l.name")
    match(q.get("q"), *search)

    def markers(ref):
        return f"""LEFT JOIN run_markers m ON m.run_id = {ref}
                   LEFT JOIN labels stop ON stop.scope = 'stopped' AND stop.ref_id = {ref}"""

    def state(alias):
        # Mirror loops.with_run_status, using a single cutoff for filter and display.
        return f"""CASE WHEN stop.ref_id IS NOT NULL THEN 'stopped'
                        WHEN {alias}.promise_seen > 0 THEN 'complete'
                        WHEN {epoch('p.last_at' if alias == 'd' else 'g.last_at')} <= m.ended_at
                            OR {alias}.{'last_call_at' if alias == 'd' else 'last_at'} < {cutoff}
                            THEN 'ended'
                        WHEN {alias}.flagged_calls > 0 THEN 'flagged'
                        ELSE 'running' END"""

    cutoff = timestamp(request.inactive_before) if run else None
    if status:
        fields["promise_seen"] = "MAX(CASE WHEN loop_flags LIKE '%completion_promise%' THEN 1 ELSE 0 END)"
        fields["flagged_calls"] = """MAX(CASE WHEN loop_flags LIKE '%repeat_tool_call%'
                                  OR loop_flags LIKE '%step_budget_exceeded%' THEN 1 ELSE 0 END)"""
        tests.append(f"{state('g')} = {bind(status)}")

    extra = "".join(f", {expr} AS {name}" for name, expr in fields.items())
    events = "" if run else ", NULL AS event_start, 0 AS event_count"
    groups = f"""SELECT {key} AS ref, MAX(timestamp) AS last_at {events} {extra}
                 FROM llm_calls WHERE {key} IS NOT NULL GROUP BY {key}"""
    if run:
        groups += " HAVING run_id NOT LIKE 'auto-run-%' OR MAX(iteration) >= 2 OR COUNT(*) >= 5"
        display = f", {state('d')} AS status"
    else:
        # Calls take precedence over hook/telemetry records for the same trace.
        event_extra = "".join(f", {event_fields.get(name, 'NULL')}" for name in fields)
        groups += f""" UNION ALL
            SELECT session_id, MAX(timestamp), MIN(timestamp), COUNT(*) {event_extra}
            FROM agent_events e
            WHERE NOT EXISTS (SELECT 1 FROM llm_calls c WHERE c.session_id = e.session_id)
            GROUP BY session_id"""
        # A session an agent labelled on its tool calls alone: no model calls
        # through the ledger and no hook or telemetry records.
        gateway_fields = {"run_id": "MAX(run_id)", "agent_name": "MAX(agent)", "person_id": ONE_PERSON}
        gateway_extra = "".join(f", {gateway_fields.get(name, 'NULL')}" for name in fields)
        first, last = (f"to_timestamp({edge}(timestamp))" if pg else f"{edge}(timestamp)" for edge in ("MIN", "MAX"))
        groups += f""" UNION ALL
            SELECT session_id, {last}, {first}, COUNT(*) {gateway_extra}
            FROM gateway_tool_calls t
            WHERE session_id IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM llm_calls c WHERE c.session_id = t.session_id)
              AND NOT EXISTS (SELECT 1 FROM agent_events e WHERE e.session_id = t.session_id)
            GROUP BY session_id"""
        display = ", p.event_start AS _start, p.event_count AS _events, p.ref AS _ref"
        # Include source attribution even on an unfiltered page.
        display += """, (CASE WHEN p.event_count > 0 THEN COALESCE(
            (SELECT MAX(source) FROM agent_events e WHERE e.session_id = p.ref), 'gateway') END) AS _source"""
        if "agent_name" in fields:
            display += ", p.agent_name AS _agent"
        else:
            display += """, (CASE WHEN p.event_count > 0 THEN
                (SELECT MAX(agent) FROM gateway_tool_calls t WHERE t.session_id = p.ref) END) AS _gateway_agent"""

    label = f"LEFT JOIN labels l ON l.scope = '{kind}' AND l.ref_id = "
    needs_label = filing or by_star or q.get("q") or (
        palette and (q.get("trace") or q.get("session") or (run and q.get("run"))))
    after = ""
    if request.cursor:
        after = f"WHERE (last_at, ref) < ({timestamp(request.cursor.timestamp)}, {bind(request.cursor.ref)})"
    agents = ""
    if request.agents:
        agg = ("json_agg(a)::text" if pg else
               "json_group_array(json_object('name', name, 'traces', traces))")
        agents = f""", (SELECT {agg} FROM (
            SELECT agent_name AS name, COUNT(*) AS traces FROM matched
            WHERE agent_name IS NOT NULL AND agent_name <> ''
            GROUP BY agent_name ORDER BY MAX(last_at) DESC, agent_name LIMIT 4
        ) a) AS _agents"""

    sql = f"""WITH grouped AS ({groups}),
        matched AS (
            SELECT g.* FROM grouped g
            {label + 'g.ref' if needs_label else ''}
            {markers('g.ref') if status else ''}
            WHERE {' AND '.join(tests) or '1 = 1'}
        ), page AS (
            SELECT * FROM matched {after}
            ORDER BY last_at DESC, ref DESC
            LIMIT {bind(request.limit + 1)} OFFSET {bind(request.offset)}
        ), details AS (
            SELECT {columns} FROM llm_calls
            WHERE {key} IN (SELECT ref FROM page)
            GROUP BY {key}
        ), meta AS (SELECT COUNT(*) AS _total {agents} FROM matched)
        SELECT d.*, meta.*, {epoch('p.last_at')} AS _ts, l.name AS label, l.pinned,
               l.icon, l.color, l.budget_usd, {_filing(kind, 'd')} AS project,
               l.project AS _own {display}
        FROM meta LEFT JOIN page p ON 1 = 1
        LEFT JOIN details d ON d.{key} = p.ref
        {label}p.ref
        {markers('p.ref') if run else ''}
        ORDER BY p.last_at DESC, p.ref DESC"""
    return sql, args
