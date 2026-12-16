"""Complete history (#122): the run and session lists page through
everything, with server-side filters, and say how much there is."""

import datetime
from urllib.parse import quote

import httpx2 as httpx
import pytest

from .conftest import openai_response


def _capture(client, session, run_id=None, model="gpt-4o", agent=None, app=None):
    headers = {"x-agenticledger-session-id": session}
    if run_id:
        headers["x-agenticledger-run-id"] = run_id
    if agent:
        headers["x-agenticledger-agent-name"] = agent
    if app:
        headers["x-agenticledger-app-id"] = app
    assert client.post("/v1/chat/completions",
                       json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                       headers=headers).status_code == 200


@pytest.fixture
def history(proxy):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))
    for i in range(7):
        _capture(client, f"s-{i}", run_id=f"run-{i}",
                 model="claude-sonnet-5" if i % 2 else "gpt-4o",
                 agent="planner" if i < 3 else "coder")
    client.put("/api/labels/run/run-1", json={"project": "alpha", "pinned": True})
    client.put("/api/labels/run/run-2", json={"project": "alpha"})
    client.put("/api/labels/run/run-3", json={"name": "the good one"})
    client.put("/api/labels/session/s-4", json={"pinned": True, "project": "beta"})
    return client


def test_runs_page_with_totals_in_the_headers(history):
    first = history.get("/api/runs?limit=3")
    assert first.status_code == 200 and len(first.json()) == 3
    assert first.headers["x-total-count"] == "7"
    assert first.headers["x-next-offset"] == "3"
    second = history.get("/api/runs?limit=3&offset=3")
    assert len(second.json()) == 3 and second.headers["x-next-offset"] == "6"
    last = history.get("/api/runs?limit=3&offset=6")
    assert len(last.json()) == 1 and "x-next-offset" not in last.headers
    ids = [r["run_id"] for p in (first, second, last) for r in p.json()]
    assert sorted(ids) == sorted(f"run-{i}" for i in range(7))
    assert len(set(ids)) == 7
    # The default page is the old default, so existing clients see no change.
    assert len(history.get("/api/runs").json()) == 7


def test_runs_filter_by_project_starred_status_model_and_text(history):
    alpha = history.get("/api/runs?project=alpha")
    assert sorted(r["run_id"] for r in alpha.json()) == ["run-1", "run-2"]
    assert alpha.headers["x-total-count"] == "2"
    assert [r["run_id"] for r in history.get("/api/runs?project=__starred__").json()] == ["run-1"]
    assert history.get("/api/runs?project=nope").json() == []
    assert history.get("/api/runs?status=running").headers["x-total-count"] == "7"
    assert history.get("/api/runs?status=stopped").json() == []
    claude = history.get("/api/runs?model=claude").json()
    assert sorted(r["run_id"] for r in claude) == ["run-1", "run-3", "run-5"]
    assert [r["run_id"] for r in history.get("/api/runs?q=good").json()] == ["run-3"]
    assert [r["run_id"] for r in history.get("/api/runs?q=run-6").json()] == ["run-6"]


def test_runs_filter_by_time_window(history):
    now = datetime.datetime.now(datetime.timezone.utc)
    future = quote((now + datetime.timedelta(minutes=5)).isoformat())
    past = quote((now - datetime.timedelta(minutes=5)).isoformat())
    assert history.get(f"/api/runs?since={past}").headers["x-total-count"] == "7"
    assert history.get(f"/api/runs?since={future}").json() == []
    assert history.get(f"/api/runs?until={past}").json() == []
    # An offset typed by hand, plus sign unencoded, still parses.
    raw_plus = (now - datetime.timedelta(minutes=5)).isoformat()
    assert history.get(f"/api/runs?since={raw_plus}").headers["x-total-count"] == "7"
    # A bare date is a valid bound too (midnight UTC).
    today = now.date().isoformat()
    assert history.get(f"/api/runs?since={today}").headers["x-total-count"] == "7"


def test_sessions_page_and_filter(history):
    page = history.get("/api/sessions?limit=2&offset=2")
    assert len(page.json()) == 2 and page.headers["x-total-count"] == "7"
    assert page.headers["x-next-offset"] == "4"
    beta = history.get("/api/sessions?project=beta").json()
    assert [s["session_id"] for s in beta] == ["s-4"]
    assert [s["session_id"] for s in history.get("/api/sessions?project=__starred__").json()] == ["s-4"]
    by_run = history.get("/api/sessions?project=run:run-2").json()
    assert [s["session_id"] for s in by_run] == ["s-2"]
    assert [s["session_id"] for s in history.get("/api/sessions?run_id=run-5").json()] == ["s-5"]
    planner = history.get("/api/sessions?q=planner").json()
    assert sorted(s["session_id"] for s in planner) == ["s-0", "s-1", "s-2"]
    assert history.get("/api/sessions?model=gpt").headers["x-total-count"] == "4"


def test_call_search_applies_all_fields_before_limiting(history):
    history.put("/api/labels/run/run-1", json={"name": "Nightly Build"})
    history.put("/api/labels/session/s-1", json={"name": "Investigate Regression"})
    # Put the desired call beyond both the normal 50 results and a cursor batch.
    for i in range(66):
        _capture(history, f"newer-{i}", run_id="run-recent", agent="other")
    plain = history.get("/api/search?q=hello").json()
    assert len(plain) == 50 and all(row["session_id"].startswith("newer-") for row in plain)
    query = {"q": "hello", "agent": "lAnn", "model": "SONNET", "project": "lPh",
             "run": "nightly", "trace": "gress", "session": "S-1"}
    hits = history.get("/api/search", params=query).json()
    assert [r["session_id"] for r in hits] == ["s-1"]
    assert hits[0]["messages"][0]["content"] == "hi"
    for field in query:
        assert history.get("/api/search", params={**query, field: "missing"}).json() == [], field
    assert history.get("/api/search", params={"q": "hello", "model": "%"}).json() == []
    assert history.get("/api/search?agent=planner").json() == []


def test_call_search_respects_project_filing_precedence(history):
    _capture(history, "bound", run_id="run-1", app="worker")
    history.post("/api/projects", json={"name": "App work", "app_id": "worker"})

    def search(project):
        rows = history.get("/api/search", params={"q": "hello", "project": project,
                                                  "run": "Run-1"}).json()
        return [r["session_id"] for r in rows]

    assert search("alpha") == ["s-1"]
    assert search("app") == ["bound"]
    history.put("/api/labels/session/bound", json={"project": "Hand filed"})
    assert search("app") == []
    assert search("Hand") == ["bound"]


def test_bad_paging_and_filters_are_400_with_the_reason(history):
    for url, words in (
        ("/api/runs?limit=0", "limit"),
        ("/api/runs?limit=501", "limit"),
        ("/api/runs?offset=-1", "offset"),
        ("/api/runs?limit=abc", "integers"),
        ("/api/runs?status=paused", "status"),
        ("/api/sessions?since=yesterday", "ISO"),
    ):
        resp = history.get(url)
        assert resp.status_code == 400, url
        assert words in resp.json()["detail"], url


def test_an_untagged_batch_reaches_loop_lens_at_five_calls(proxy):
    """No run id, no session id, one inferred iteration (a batch script:
    the same system prompt, a different item each call): hidden while
    small, shown as a job once it has five calls."""
    import httpx2 as httpx

    from .conftest import openai_response
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))

    def body(i):
        return {"model": "gpt-4o", "messages": [
            {"role": "system", "content": "You are a claims handler. Decide the claim."},
            {"role": "user", "content": f"claim {i}"}]}

    for i in range(4):
        assert client.post("/v1/chat/completions", json=body(i)).status_code == 200
    assert client.get("/api/runs").json() == []
    assert client.post("/v1/chat/completions", json=body(4)).status_code == 200
    runs = client.get("/api/runs").json()
    assert len(runs) == 1 and runs[0]["run_id"].startswith("auto-run-") and runs[0]["call_count"] == 5


@pytest.mark.parametrize("kind", ["session", "run"])
def test_large_history_ties_and_live_insert(proxy, kind):
    """Tie breaker must survive inserts and filters must precede pagination."""
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))
    store = client.app.state.store

    async def seed():
        # Every row has the same activity time, including on Postgres.
        insert = """INSERT INTO llm_calls
            (action_id, session_id, run_id, timestamp, model_id, provider, messages, agent_name)
            SELECT 'a-' || i, 's-' || i, 'r-' || i, {}, 'x', 'openai', '[]', 'bot-' || (i%2)
            FROM {}"""
        if hasattr(store, "_pool"):
            await store._pool.execute(insert.format(
                "to_timestamp(1700000000.123456)", "generate_series(10000,16000) n(i)"))
        else:
            await store._db.execute(
                "WITH RECURSIVE n(i) AS (SELECT 10000 UNION ALL SELECT i+1 FROM n WHERE i<16000) "
                + insert.format("1700000000.123456", "n"))
            await store._db.commit()

    client.portal.call(seed)
    url, key = f"/api/{kind}s", kind + "_id"
    prefix = kind[0] + "-"
    first = client.get(url, params={"limit": 500})
    assert first.headers["x-total-count"] == "6001"
    assert first.json()[0][key] == prefix + "16000"
    ids = [row[key] for row in first.json()]
    _capture(client, "live", run_id="live")
    page = first
    while cursor := page.headers.get("x-next-cursor"):
        page = client.get(url, params={"limit": 500, "cursor": cursor})
        assert page.headers["x-total-count"] == "6002"
        assert int(page.headers["x-offset"]) == len(ids)
        ids.extend(row[key] for row in page.json())
    assert ids == [prefix + str(i) for i in range(16000, 9999, -1)]
    oldest = prefix + "10000"
    client.put(f"/api/labels/{kind}/{oldest}", json={"name": "Oldest match", "project": "Archive"})
    hit = client.get(url, params={"q": "oldest", "project": "Archive", "limit": 1})
    assert hit.headers["x-total-count"] == "1"
    assert hit.json()[0][key] == oldest
    empty = client.get(url, params={"offset": 7000})
    assert empty.json() == [] and empty.headers["x-total-count"] == "6002"


def test_palette_combines_filters_and_counts_agents_before_limiting(history):
    sessions = history.get("/api/sessions", params={
        "palette": 1, "project": "LPH", "q": "run", "trace": "s-", "limit": 1})
    assert sessions.headers["x-total-count"] == "2"
    assert sessions.json()[0]["project_auto"]
    import json
    assert json.loads(sessions.headers["x-palette-agents"]) == [{"name": "planner", "traces": 2}]
    runs = history.get("/api/runs?palette=1&run=GOOd&q=RUN")
    assert [r["run_id"] for r in runs.json()] == ["run-3"]
    assert history.get("/api/runs?palette=1&agent=planner").json() == []
    assert history.get("/api/sessions?palette=1&q=%25").json() == []


def test_invalid_and_cross_list_cursors(history):
    cursor = history.get("/api/runs?limit=1").headers["x-next-cursor"]
    for url, params in (("/api/runs", {"cursor": "??"}),
                        ("/api/runs", {"cursor": cursor, "offset": 1}),
                        ("/api/sessions", {"cursor": cursor})):
        assert history.get(url, params=params).status_code == 400
