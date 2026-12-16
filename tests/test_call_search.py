"""Call search filters run in the database before the response limit."""

import httpx2 as httpx

from .conftest import openai_response
from .test_history import _capture
from .test_store import make_req, save_call


def test_search_page_limit_and_no_bulk_label_reads(proxy, monkeypatch):
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()))
    for n in range(12):
        _capture(client, f"s-{n}", run_id="batch", agent="planner" if n < 10 else "coder")
    client.put("/api/labels/run/batch", json={"name": "Nightly", "project": "Acme"})

    async def unexpected(*args):
        raise AssertionError("search should not load the whole label catalogue")

    monkeypatch.setattr(client.app.state.store, "get_labels", unexpected)
    params = {"q": "hello", "agent": "planner", "run": "night", "project": "acme", "limit": 8}
    hits = client.get("/api/search", params=params).json()
    assert [r["session_id"] for r in hits] == [f"s-{n}" for n in range(9, 1, -1)]
    assert len(client.get("/api/search?q=hello&limit=8").json()) == 8
    assert len(client.get("/api/search?q=hello&limit=500").json()) == 12
    for invalid in ("0", "501", "eight"):
        assert client.get(f"/api/search?q=hello&limit={invalid}").status_code == 400


async def test_search_unicode_literal_fields_and_large_scope(store):
    action = await save_call(store, req=make_req(model_id="Oﬃce_100%"),
                             session_id="ΣΥΣ", run_id="Fuß", agent_name="Straße")
    await store.set_label("session", "ΣΥΣ", name="Maße", project="Österreich")
    await store.set_label("run", "Fuß", name="Größe", project="Österreich")
    filters = {"trace": "συς", "session": "masse", "agent": "strasse",
               "model": "OFFICE_100%", "project": "öster", "run": "GRÖSSE"}
    scope = frozenset(["Österreich", *(f"other-{n}" for n in range(2000))])
    hits = await store.search("hello", filters=filters, projects=scope)
    assert [r["action_id"] for r in hits] == [action]
    assert not await store.search("hello", filters={"model": "office_1_0%"})
    assert not await store.search("hello", filters={"run": "fu%s"})
    assert not await store.search("hello", projects=frozenset({"österreich"}))
    assert not await store.search("hello", projects=frozenset())


async def test_search_uses_visible_parent_names_only_and_latest_app_binding(store):
    visible = await save_call(store, session_id="shared", run_id="mixed", app_id="app-a")
    await save_call(store, session_id="shared", run_id="mixed", app_id="app-z")
    await store.set_label("session", "shared", name="Private trace")
    await store.set_label("run", "mixed", name="Private run")
    await store.set_label("project", "old", name="app-a")
    await store.set_label("project", "public", name="app-a")
    await store.set_label("project", "other", name="app-z")
    assert (await store.get_project_rules())["app-a"] == "public"
    scope = frozenset({"public"})
    # Parent rows use MAX(app_id), so these titles remain hidden even
    # though one call exposes both IDs.
    for key in ("run", "trace", "session"):
        assert not await store.search("hello", filters={key: "private"}, projects=scope)
    ids = {"run": "mixed", "session": "shared"}
    hits = await store.search("hello", filters=ids, projects=scope)
    assert [r["action_id"] for r in hits] == [visible]
    assert not await store.search("hello", projects=frozenset({"old"}))
