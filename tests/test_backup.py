"""A backup proves that it restores, and a restore neither loses a record nor brings back access that was taken away."""
import os
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from agenticledger import backup, cli
from agenticledger.proxy.app import create_app

from .conftest import openai_response

ADMIN = {"x-agenticledger-api-key": "master"}


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master")


@contextmanager
def ledger(path, **more):
    app = create_app("https://api.openai.com", f"sqlite:///{path}", **more)
    with TestClient(app) as client:
        app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json=openai_response())))
        yield client


def call(client, n, user="ada"):
    return client.post("/v1/chat/completions", headers={
        **ADMIN, "x-agenticledger-session-id": f"s{n}", "x-agenticledger-user-id": user},
        json={"model": "gpt-4o", "messages": [{"role": "user", "content": f"question {n}"}]})


def count(path, table="llm_calls", where="1"):
    with sqlite3.connect(path) as db:
        return db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


@pytest.fixture
def used(tmp_path):
    path = tmp_path / "ledger.db"
    with ledger(path) as c:
        for n in range(5):
            assert call(c, n).status_code == 200
        c.post("/api/tokens", headers=ADMIN, json={"name": "k", "role": "viewer"})
    assert count(path) == 5
    return path


def test_every_record_comes_back(used, tmp_path):
    made = tmp_path / "one.backup"
    _, _, listed, audit = backup.back_up(used, made)
    assert listed["llm_calls"][0] == 5 and audit.startswith("unbroken")
    assert stat.S_IMODE(os.stat(made).st_mode) == 0o600
    new = tmp_path / "elsewhere" / "new.db"
    done = backup.restore(made, new)
    before, after = backup.contents(used), backup.contents(new)
    assert {t for t in before if before[t] != after[t]} == {"audit_log"}    # only the note that it was restored
    assert after["audit_log"][0] == before["audit_log"][0] + 1 and done["aside"] is None
    assert backup.CONTENTS not in {n for (n,) in sqlite3.connect(new).execute("SELECT name FROM sqlite_master")}
    with ledger(new) as c:
        assert c.get("/api/audit/verify", headers=ADMIN).json()["ok"] is True
        assert call(c, 9).status_code == 200
    assert count(new) == 6
    assert not list(tmp_path.rglob(".ledger-*"))


def test_a_backup_made_during_calls_is_one_moment(used, tmp_path):
    with ledger(used) as c:
        stop, sent = threading.Event(), []

        def busy():
            while not stop.is_set():
                sent.append(call(c, len(sent) + 100).status_code)
        thread = threading.Thread(target=busy)
        thread.start()
        try:
            sizes = [backup.back_up(used, tmp_path / f"{n}.backup")[2]["llm_calls"][0] for n in range(5)]
        finally:
            stop.set()
            thread.join()
    assert set(sent) == {200} and sizes == sorted(sizes) and sizes[-1] > 5
    assert count(used) == 5 + len(sent)         # and the ledger lost nothing to it


@pytest.mark.parametrize("harm", ["UPDATE llm_calls SET session_id='x' WHERE rowid=1", "DELETE FROM audit_log",
                                  "DROP TABLE people", "CREATE TABLE more (a)", None])
def test_a_changed_or_damaged_backup_is_refused(used, tmp_path, harm):
    made = tmp_path / "one.backup"
    backup.back_up(used, made)
    if harm:
        with sqlite3.connect(made) as db:
            db.execute(harm)
    else:
        whole = made.read_bytes()
        made.write_bytes(whole[:len(whole) // 2])
    before = backup.contents(used)
    with pytest.raises(backup.Refused):
        backup.restore(made, used, replace=True)
    assert backup.contents(used) == before and not list(tmp_path.glob("*.before-restore-*"))


def test_an_ordinary_database_is_not_a_backup(used, tmp_path):
    with pytest.raises(backup.Refused, match="not a backup"):
        backup.prove(used)
    with pytest.raises(backup.Refused, match="already exists"):
        backup.back_up(used, used)
    with pytest.raises(backup.Refused, match="no database"):
        backup.back_up(tmp_path / "none.db", tmp_path / "x.backup")
    assert not (tmp_path / "none.db").exists()


def test_what_was_taken_away_since_stays_away(used, tmp_path):
    with sqlite3.connect(used) as db:
        db.execute("INSERT INTO people (id,issuer,subject,email,role,created_at,last_login_at) "
                   "VALUES ('p1','i','s','carol@example.org','viewer',1,1)")
    with ledger(used) as c:
        key = c.post("/api/tokens", headers=ADMIN, json={"name": "leaked", "role": "viewer"}).json()
        call(c, 50, user="zoe")
        call(c, 51)
    made = tmp_path / "one.backup"
    backup.back_up(used, made)
    time.sleep(0.01)
    with ledger(used) as c:
        assert c.delete(f"/api/tokens/{key['token_id']}", headers=ADMIN).status_code == 200
        assert c.post("/api/people/p1/remove", headers=ADMIN).status_code == 200
        assert c.delete("/api/users/zoe", headers=ADMIN).status_code == 200
        assert c.delete("/api/sessions/s51", headers=ADMIN).status_code == 200
        call(c, 99)
    with pytest.raises(backup.Refused, match="--replace"):
        backup.restore(made, used)
    done = backup.restore(made, used, replace=True)
    assert done["again"] == {"people": 1, "keys": 1, "erased": 2}
    assert count(done["aside"], where="session_id='s99'") == 1 and count(used, where="session_id='s99'") == 0
    assert count(used) == 5 and count(used, "people", "removed_at IS NOT NULL") == 1
    with ledger(used) as c:
        assert c.get("/api/sessions", headers={"x-agenticledger-api-key": key["token"]}).status_code in (401, 403)
        assert c.get("/api/audit/verify", headers=ADMIN).json()["ok"] is True
        assert "2 users or sessions erased" in c.get("/api/audit?action=restore_backup", headers=ADMIN).text


def test_a_ledger_too_damaged_to_read_can_still_be_replaced(used, tmp_path):
    made = tmp_path / "one.backup"
    backup.back_up(used, made)
    used.write_bytes(b"not a database at all" * 500)
    assert backup.restore(made, used, replace=True)["again"] is None
    assert count(used) == 5


def test_a_keyed_audit_trail_needs_its_key(tmp_path, monkeypatch):
    path = tmp_path / "keyed.db"
    with ledger(path, audit_hmac_key="chain-key") as c:
        c.post("/api/tokens", headers=ADMIN, json={"name": "k", "role": "viewer"})
    assert backup.back_up(path, tmp_path / "a.backup")[3].startswith("not checked")
    monkeypatch.setenv("AGENTICLEDGER_AUDIT_HMAC_KEY", "chain-key")
    assert backup.prove(tmp_path / "a.backup")[3].startswith("unbroken")
    monkeypatch.setenv("AGENTICLEDGER_AUDIT_HMAC_KEY", "another")
    assert backup.prove(tmp_path / "a.backup")[3].startswith("BROKEN")


def test_the_commands(used, tmp_path, monkeypatch, capsys):
    from agenticledger import service
    monkeypatch.setenv("AGENTICLEDGER_DSN", f"sqlite:///{used}")
    monkeypatch.setattr(service, "_read_pid", lambda: None)
    monkeypatch.setattr(service, "_health", lambda port: None)
    made = str(tmp_path / "one.backup")
    assert cli.main(["backup", made]) == 0 and "5 model calls" in capsys.readouterr().out
    assert cli.main(["backup", "--check", made]) == 0 and "This backup restores." in capsys.readouterr().out
    assert cli.main(["restore", made]) == 1 and "--replace" in capsys.readouterr().out
    assert cli.main(["restore", made, "--to", str(tmp_path / "copy.db")]) == 0
    assert "CHECK THIS" in capsys.readouterr().out
    assert cli.main(["restore", made, "--replace"]) == 0 and "kept at" in capsys.readouterr().out
    monkeypatch.setattr(service, "_health", lambda port: {"status": "ok"})
    assert cli.main(["restore", made, "--replace"]) == 1 and "Stop it first" in capsys.readouterr().out
    monkeypatch.setenv("AGENTICLEDGER_DSN", "postgresql://u:secret@h/d")
    assert cli.main(["backup", str(tmp_path / "pg.backup")]) == 1
    said = capsys.readouterr().out
    assert "pg_dump" in said and "secret" not in said
