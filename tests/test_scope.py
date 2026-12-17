"""Scoped access (0.16, second half): a signed-in person whose groups map
to projects sees exactly those projects, everywhere the ledger reads."""

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from agenticledger.idp import DEFAULT_CLIENT_ID, LocalIdP
from agenticledger.proxy.oidc import OIDCConfig, parse_role_map, parse_scope_map, projects_for

from .conftest import openai_response
from .test_oidc import ISSUER, sign_in

ROLE_MAP = "ledger-admins=admin,ledger-editors=editor,ledger-viewers=viewer,team-alpha=editor"
SCOPE_MAP = "team-alpha=alpha,team-alpha=alpha-infra"


def test_scope_map_parses_and_grants_the_union():
    m = parse_scope_map(SCOPE_MAP + ", platform=beta")
    assert m == {"team-alpha": {"alpha", "alpha-infra"}, "platform": {"beta"}}
    assert projects_for(["team-alpha", "staff"], m) == ["alpha", "alpha-infra"]
    assert projects_for(["team-alpha", "platform"], m) == ["alpha", "alpha-infra", "beta"]
    # No scoped group at all: unscoped, sees everything the role allows.
    assert projects_for(["staff"], m) is None
    assert projects_for(["team-alpha"], {}) is None
    with pytest.raises(ValueError):
        parse_scope_map("no-equals")


@pytest.fixture
def world(proxy):
    """A ledger with work filed under alpha, beta and nothing, and a
    provider whose 'erin' is in team-alpha (editor, scoped to alpha and
    alpha-infra) and 'alice' is an unscoped admin."""
    idp = LocalIdP(issuer=ISSUER)
    idp.users["erin"] = ["team-alpha", "staff"]
    idp.users["sam"] = ["team-alpha", "ledger-admins"]
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()),
                   oidc_config=OIDCConfig(issuer=ISSUER, client_id=DEFAULT_CLIENT_ID,
                                          role_map=parse_role_map(ROLE_MAP),
                                          scope_map=parse_scope_map(SCOPE_MAP),
                                          public_url="http://testserver"))
    idp_app = idp.app()
    client.app.state.oidc.transport = httpx.ASGITransport(app=idp_app)
    idp_client = TestClient(idp_app)

    def call(session, run_id, text="hello there"):
        headers = {"x-agenticledger-session-id": session, "x-agenticledger-run-id": run_id}
        assert client.post("/v1/chat/completions",
                           json={"model": "gpt-4o",
                                 "messages": [{"role": "user", "content": text}]},
                           headers=headers).status_code == 200

    call("s-alpha", "run-alpha", "alpha secret handshake")
    call("s-beta", "run-beta", "beta secret handshake")
    call("s-none", "run-none", "nobody filed this one")
    call("s-inherit", "run-alpha", "inherited from the run")
    # Filing: the run alpha is filed (its sessions inherit), s-beta by hand,
    # and s-none stays unfiled.
    sign_in(client, idp_client, "alice")
    same = {"sec-fetch-site": "same-origin"}
    assert client.put("/api/labels/run/run-alpha", json={"project": "alpha"},
                      headers=same).status_code == 200
    assert client.put("/api/labels/session/s-beta", json={"project": "beta"},
                      headers=same).status_code == 200
    ids = {r["session_id"]: r for r in client.get("/session/s-alpha").json()}
    client.post("/auth/logout", headers=same)
    client.cookies.clear()
    return client, idp_client, next(iter(ids))


def _erin(world):
    client, idp_client, _ = world
    assert sign_in(client, idp_client, "erin").status_code == 302
    me = client.get("/api/whoami").json()
    assert me["role"] == "editor" and me["projects"] == ["alpha", "alpha-infra"]
    return client


def test_lists_show_only_the_scope_and_unfiled_stays_hidden(world):
    client = _erin(world)
    sessions = client.get("/api/sessions")
    assert sorted(s["session_id"] for s in sessions.json()) == ["s-alpha", "s-inherit"]
    assert sessions.headers["x-total-count"] == "2"
    runs = client.get("/api/runs")
    assert [r["run_id"] for r in runs.json()] == ["run-alpha"]
    assert client.get("/api/projects").json()["projects"] == ["alpha"]
    # An unscoped admin sees all of it.
    client.cookies.clear()
    world_client, idp_client, _ = world
    sign_in(world_client, idp_client, "alice")
    assert world_client.get("/api/sessions").headers["x-total-count"] == "4"
    assert sorted(world_client.get("/api/projects").json()["projects"]) == ["alpha", "beta"]


def test_single_reads_outside_the_scope_are_not_found(world):
    client = _erin(world)
    assert client.get("/session/s-alpha").status_code == 200
    assert client.get("/session/s-inherit").status_code == 200
    for sid in ("s-beta", "s-none"):
        assert client.get(f"/session/{sid}").status_code == 404, sid
        assert client.get(f"/export/{sid}").status_code == 404, sid
        assert client.get(f"/export/{sid}/report").status_code == 404, sid
        assert client.get(f"/api/sessions/{sid}/tools").status_code == 404, sid
        assert client.get(f"/api/sessions/{sid}/loop-block").status_code == 404, sid
    assert client.get("/api/runs/run-alpha").status_code == 200
    for rid in ("run-beta", "run-none"):
        assert client.get(f"/api/runs/{rid}").status_code == 404, rid
        assert client.get(f"/api/runs/{rid}/iterations").status_code == 404, rid
        assert client.get(f"/api/runs/{rid}/flags").status_code == 404, rid
        assert client.get(f"/api/runs/{rid}/cache-audit").status_code == 404, rid
    assert client.get("/api/whatif?model=gpt-4o&session_id=s-alpha").status_code == 200
    assert client.get("/api/whatif?model=gpt-4o&session_id=s-beta").status_code == 404


def test_calls_search_and_mcp_follow_the_scope(world):
    client = _erin(world)
    beta_call = client.get("/api/search?q=beta+secret").json()
    assert beta_call == []
    alpha_hits = client.get("/api/search?q=secret+handshake").json()
    assert {h["session_id"] for h in alpha_hits} == {"s-alpha"}
    action = alpha_hits[0]["action_id"]
    assert client.get(f"/explain/{action}").status_code == 200
    assert client.get(f"/api/calls/{action}").status_code == 200
    # A call from an unscoped session, found by an unscoped reader, is
    # not found by erin.
    client.cookies.clear()
    world_client, idp_client, _ = world
    sign_in(world_client, idp_client, "alice")
    beta_action = world_client.get("/api/search?q=beta+secret").json()[0]["action_id"]
    world_client.cookies.clear()
    sign_in(world_client, idp_client, "erin")
    assert world_client.get(f"/explain/{beta_action}").status_code == 404
    assert world_client.get(f"/api/calls/{beta_action}").status_code == 404

    def mcp(name, **args):
        return world_client.post("/mcp", headers={"sec-fetch-site": "same-origin"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}}).json()

    listed = mcp("list_sessions")["result"]["content"][0]["text"]
    assert "s-alpha" in listed and "s-beta" not in listed and "s-none" not in listed
    runs = mcp("list_runs")["result"]["content"][0]["text"]
    assert "run-alpha" in runs and "run-beta" not in runs
    assert "error" in mcp("get_session", session_id="s-beta")
    assert "error" in mcp("get_run_status", run_id="run-none")
    assert "error" in mcp("explain", action_id=beta_action)
    assert "No results" in mcp("search", query="beta secret")["result"]["content"][0]["text"]


def test_search_filters_do_not_reveal_a_hidden_parent_label(world):
    client, idp_client, _ = world
    sign_in(client, idp_client, "alice")
    same = {"sec-fetch-site": "same-origin"}
    # The trace belongs to alpha, but its parent run still belongs to beta.
    for target, name, project in (("run/run-beta", "Private title", "beta"),
                                  ("session/s-beta", "Shared trace", "alpha"),
                                  ("run/run-alpha", "Visible title", "alpha")):
        assert client.put(f"/api/labels/{target}", json={"name": name, "project": project},
                          headers=same).status_code == 200
    assert len(client.get("/api/search?q=secret&run=private").json()) == 1
    client.cookies.clear()
    client = _erin(world)
    assert client.get("/api/search?q=secret&run=private").json() == []
    assert client.get("/api/search?q=secret&project=beta").json() == []
    hits = client.get("/api/search?q=secret&run=beta&trace=shared").json()
    assert [r["session_id"] for r in hits] == ["s-beta"]
    hits = client.get("/api/search?q=secret&run=visible&session=s-alpha").json()
    assert [r["session_id"] for r in hits] == ["s-alpha"]


def test_reports_count_only_the_scope(world):
    client = _erin(world)
    report = client.get("/api/reports?days=1").json()
    assert report["totals"]["call_count"] == 2
    assert [p["project"] for p in report["projects"]] == ["alpha"]
    client.cookies.clear()
    world_client, idp_client, _ = world
    sign_in(world_client, idp_client, "alice")
    assert world_client.get("/api/reports?days=1").json()["totals"]["call_count"] == 4


def test_mutations_outside_the_scope_are_refused(world):
    client = _erin(world)
    same = {"sec-fetch-site": "same-origin"}
    assert client.delete("/api/projects/beta?purge=true", headers=same).status_code == 404
    assert client.post("/api/runs/run-beta/stop", headers=same).status_code == 404
    assert client.delete("/api/runs/run-beta/stop", headers=same).status_code == 404
    assert client.post("/api/runs/run-none/end", headers=same).status_code == 404
    assert client.delete("/api/sessions/s-beta", headers=same).status_code == 404
    assert client.put("/api/labels/session/s-beta", json={"name": "x"},
                      headers=same).status_code == 404
    # Inside the scope, work; but filing under a project outside it is refused.
    assert client.post("/api/runs/run-alpha/stop", headers=same).status_code == 200
    assert client.delete("/api/runs/run-alpha/stop", headers=same).is_success
    assert client.put("/api/labels/session/s-alpha", json={"name": "mine"},
                      headers=same).status_code == 200
    moved = client.put("/api/labels/session/s-alpha", json={"project": "beta"}, headers=same)
    assert moved.status_code == 403 and "your scope" in moved.json()["detail"]
    assert client.put("/api/labels/session/s-alpha", json={"project": "alpha-infra"},
                      headers=same).status_code == 200
    # The audit trail names the scope on the login row.
    client.cookies.clear()
    world_client, idp_client, _ = world
    sign_in(world_client, idp_client, "alice")
    login = [r for r in world_client.get("/api/audit").json()
             if r["action"] == "login" and r["actor"] == "erin@example.test"][0]
    assert "scope=alpha,alpha-infra" in login["details"]
    people = {p["email"]: p for p in world_client.get("/api/people").json()}
    assert people["erin@example.test"]["projects"] == ["alpha", "alpha-infra"]
    assert people["alice@example.test"]["projects"] is None


def test_scoped_admin_cannot_erase_a_user_across_projects(world):
    client, idp_client, _ = world
    assert sign_in(client, idp_client, "sam").status_code == 302
    assert client.get("/api/whoami").json()["role"] == "admin"
    same = {"sec-fetch-site": "same-origin"}
    assert client.delete("/api/users/example", headers=same).status_code == 403
    for path in ("/api/governance", "/api/governance/report", "/api/audit", "/api/audit/verify"):
        assert client.get(path).status_code == 403
    assert client.post("/api/governance/approvals/example", headers=same, json={}).status_code == 403
    assert not client.get("/api/stop").json()["can_control"]
    for path in ("people", "share", "share/qr.svg", "settings", "config"):
        assert client.get("/api/" + path).status_code == 403
    for path in ("stop", "redetect", "people/example/signout", "notifications/test", "pricing/reprice"):
        assert client.post("/api/" + path, headers=same).status_code == 403
    assert client.delete("/api/stop", headers=same).status_code == 403
    assert client.put("/api/config", headers=same, json={}).status_code == 403
    assert client.get("/api/platform").status_code == 403
    assert client.get("/api/agents").status_code == 403
    assert client.post("/api/agents/support/credentials", headers=same, json={}).status_code == 403
    assert client.post("/api/tokens", headers=same, json={"role": "admin", "name": "root"}).status_code == 403
    assert client.get("/api/tokens").status_code == 403
    assert client.delete("/api/tokens/id", headers=same).status_code == 403
    assert client.delete("/api/projects/alpha?purge=true", headers=same).json()["sessions_deleted"] == 2
    client.cookies.clear()
    sign_in(client, idp_client, "alice")
    remaining = {r["session_id"] for r in client.get("/api/sessions").json()}
    assert remaining == {"s-beta", "s-none"}


def test_keys_and_the_open_dashboard_stay_unscoped(proxy):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))
    assert client.post("/v1/chat/completions",
                       json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                       headers={"x-agenticledger-session-id": "open"}).status_code == 200
    me = client.get("/api/whoami").json()
    assert me["source"] == "open" and me.get("projects") is None
    assert client.get("/session/open").status_code == 200


def test_mixed_groups_check_all_calls_and_explicit_session_filing(world):
    client, idp_client, _ = world
    same = {"sec-fetch-site": "same-origin"}
    sign_in(client, idp_client, "alice")
    assert client.put("/api/labels/run/run-0", json={"project": "beta"}, headers=same).is_success
    for parent in ("run/run-alpha", "session/split"):
        assert client.put(f"/api/labels/{parent}", json={"name": "shared-label"}, headers=same).is_success
    for sid, rid in (("split", "run-alpha"), ("split", "run-0"), ("s-beta", "run-alpha")):
        assert client.post("/v1/chat/completions", json={
            "model": "gpt-4o", "messages": [{"role": "user", "content": "mixed"}]},
            headers={"x-agenticledger-session-id": sid, "x-agenticledger-run-id": rid}).is_success
    client.cookies.clear()
    client = _erin(world)

    # The first call and MAX(run_id) both belong to alpha. One member of
    # the trace belongs to beta. A distinct beta trace also shares the run.
    assert client.get("/api/sessions").headers["x-total-count"] == "2"
    assert client.get("/api/runs").headers["x-total-count"] == "0"
    assert client.get("/api/reports").json()["totals"]["call_count"] == 2
    for url in ("/session/split", "/export/split", "/export/split/report",
                "/api/sessions/split/tools", "/api/sessions/split/events", "/api/traces/split/steps",
                "/api/whatif?session_id=split&model=gpt-4o", "/api/runs/run-alpha",
                "/api/runs/run-alpha/calls", "/api/runs/run-alpha/cache-audit"):
        assert client.get(url).status_code == 404, url
    for tool, args in (("get_session", {"session_id": "split"}),
                       ("get_run_status", {"run_id": "run-alpha"})):
        result = client.post("/mcp", headers=same, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": args}}).json()
        assert "error" in result
    assert client.delete("/api/sessions/split", headers=same).status_code == 404
    assert client.delete("/api/projects/alpha?purge=true", headers=same).status_code == 409
    assert len(client.get("/api/search?q=mixed").json()) == 1
    for key in ("run", "trace"):
        assert client.get(f"/api/search?q=mixed&{key}=shared-label").json() == []

    client.cookies.clear()
    sign_in(client, idp_client, "alice")
    assert len(client.get("/session/split").json()) == 2
    for sid in ("split", "s-beta"):
        assert client.put(f"/api/labels/session/{sid}", json={"project": "alpha"},
                          headers=same).is_success
    client.cookies.clear()
    client = _erin(world)
    assert len(client.get("/session/split").json()) == 2
    assert client.get("/api/runs/run-alpha/calls").is_success
    assert client.get("/api/runs").headers["x-total-count"] == "1"
    for key in ("run", "trace"):
        assert len(client.get(f"/api/search?q=mixed&{key}=shared-label").json()) == 2


def test_scoped_project_changes_and_event_only_trace(world):
    client, idp_client, _ = world
    same = {"sec-fetch-site": "same-origin"}
    sign_in(client, idp_client, "alice")
    assert client.post("/v1/hooks/claude-code", json={
        "session_id": "event", "hook_event_name": "SessionStart"}).is_success
    assert client.put("/api/labels/session/event", json={"project": "alpha"}, headers=same).is_success
    client.cookies.clear()
    client = _erin(world)
    assert client.get("/api/traces/event/steps").is_success
    assert client.get("/api/sessions/event/events").json()[0]["event"] == "SessionStart"
    assert client.post("/api/projects", json={"name": "beta"}, headers=same).status_code == 403
    assert client.post("/api/projects", json={"name": "alpha", "app_id": "x"},
                       headers=same).status_code == 403
    assert client.put("/api/projects/beta", json={"name": "alpha"}, headers=same).status_code == 404
    assert client.put("/api/projects/alpha", json={"name": "beta"}, headers=same).status_code == 403


def test_scoped_socket_uses_refresh_without_other_projects_metadata(world):
    client = _erin(world)
    ticket = client.post("/api/ws/ticket", headers={"sec-fetch-site": "same-origin"}).json()["ticket"]
    with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
        assert client.post("/v1/hooks/claude-code", json={
            "session_id": "s-beta", "hook_event_name": "SessionStart"}).is_success
        assert ws.receive_json() == {"type": "refresh"}


def test_replay_evaluation_requires_access_to_source_and_separately_filed_copy(world):
    from .test_store import save_call

    client, idp_client, _ = world
    store = client.app.state.store
    source, = client.portal.call(store.get_session, "s-alpha")
    action = source["action_id"]

    async def seed():
        job = {"job_id": "saved", "scope": "session", "ref_id": "s-alpha",
               "model": "gpt-4o", "provider": "openai", "started_at": 1,
               "replay_session_id": "replay-copy"}
        await store.start_replay(job, [source])
        result = await save_call(store, action_id="saved-result", session_id="replay-copy",
                                 parent_action_id=action, framework="replay")
        await store.record_replay("saved", 0, {"replay_action_id": result, "status": "ok"})
        await store.set_label("session", "replay-copy", project="beta")

    client.portal.call(seed)
    _erin(world)
    path = "/api/replay/jobs/saved"
    payload = {"checks": [{"action_id": action, "contains": "hello"}]}
    same = {"sec-fetch-site": "same-origin"}
    assert client.get("/api/replay/jobs").json()["jobs"] == []
    assert client.get(path).status_code == 404
    assert client.post(path + "/evaluate", headers=same, json=payload).status_code == 404
    client.cookies.clear()
    sign_in(client, idp_client, "alice")
    assert client.get(path).status_code == 200
    assert client.post(path + "/evaluate", headers=same, json=payload).status_code == 200


def test_replay_preview_respects_project_visibility(world):
    client = _erin(world)
    prefix = "/api/replay/preview?model=gpt-4o-mini&"
    assert client.get(prefix + "session_id=s-alpha").json()["eligible"] == 1
    for selector in ("session_id=s-beta", "run_id=run-beta", "session_id=s-none"):
        assert client.get(prefix + selector).json() == client.get(prefix + "session_id=absent").json()


def test_dataset_scopes_follow_source_calls_across_revisions(world):
    client = _erin(world)
    same = {"sec-fetch-site": "same-origin"}
    aid = client.get("/session/s-alpha").json()[0]["action_id"]
    data = {"name": "Alpha", "cases": [{"action_id": aid}]}
    root = "/api/datasets"
    assert client.post(root, json=data).status_code == 403
    created = client.post(root, json=data, headers=same)
    assert created.is_success, created.text
    url = root + "/" + created.json()["dataset_id"]
    assert client.get(url).json()["project"] == "alpha"
    assert client.put(url, json=dict(data, version=1, cases=[{"input": "new"}]), headers=same).is_success
    assert client.post(root, json=dict(data, project="beta"), headers=same).status_code == 403
    client.cookies.clear()
    sign_in(client, world[1], "alice")
    assert client.put("/api/labels/session/s-alpha", json={"project": "beta"}, headers=same).is_success
    client.cookies.clear()
    _erin(world)
    assert client.get(root).json()["datasets"] == []
    assert client.get(url + "/export?version=1").status_code == 404
    assert client.get(url).status_code == 404
    assert client.post(root, json=data, headers=same).status_code == 404
    assert client.delete(url + "?version=2", headers=same).status_code == 404


def test_dataset_replay_reports_follow_scoped_source_and_copy(world):
    client, idp, _ = world
    _erin(world)
    same = {"sec-fetch-site": "same-origin"}
    store = client.app.state.store
    source, = client.get("/session/s-alpha").json()
    case = {"action_id": source["action_id"], "verify": True, "checks": {"contains": "hello"}}
    pin = client.post("/api/datasets", headers=same, json={"name": "Test", "cases": [case]}).json()
    ref = pin["dataset_id"]
    job = dict(scope="dataset", ref_id=ref, dataset_version=1, model="other", job_id="bulk",
               provider="openai", replay_session_id="replay-dataset-bulk", started_at=1)
    client.portal.call(store.start_replay, job, [source])
    query = dict(scope="dataset", ref_id=ref, version=1)
    assert client.get("/api/replay/preview", params=pin).json()["eligible"] == 1
    assert client.get("/api/replay/jobs", params=query).json()["jobs"][0]["job_id"] == "bulk"
    assert client.get("/api/replay/jobs/bulk").json()["report"]["cancelled"] == 1
    opportunities = "/api/replay/opportunities"
    assert client.get(opportunities).json()["datasets"][0]["candidates"][0]["job_id"] == "bulk"
    client.cookies.clear()
    sign_in(client, idp, "alice")
    for session in ("replay-dataset-bulk", "s-alpha"):
        assert client.put("/api/labels/session/" + session, json={"project": "beta"}, headers=same).is_success
        client.cookies.clear()
        _erin(world)
        assert client.get("/api/replay/jobs", params=query).json()["jobs"] == []
        assert client.get("/api/replay/jobs/bulk").status_code == 404
        rows = client.get(opportunities).json()["datasets"]
        if session == "s-alpha":
            assert rows == []
        else:
            assert len(rows) == 1 and not rows[0]["candidates"]
        review_url = "/api/replay/jobs/bulk/reviews"
        assert client.get(review_url, params={"action_id": source["action_id"]}).status_code == 404
        assert client.post(review_url + "/human", headers=same,
                           json={"action_id": source["action_id"], "verdict": "pass"}).status_code == 404
        assert client.post("/api/replay/regression", headers=same,
                           json=dict(pin, candidate_job_id="bulk")).status_code == 404
        if session == "s-alpha":
            assert client.get("/api/replay/preview", params=pin).status_code == 404
        client.cookies.clear()
        sign_in(client, idp, "alice")
        assert client.put("/api/labels/session/" + session, json={"project": "alpha"}, headers=same).is_success
