"""End-to-end test of the stdio MCP transport (`agenticledger mcp`)."""

import json
import subprocess
import sys


def test_stdio_transport_answers_initialize_and_tools(tmp_path):
    """The exact conversation a subprocess MCP client (or Glama's harness)
    has with the server: initialize → initialized → tools/list, over
    newline-delimited JSON on stdin/stdout."""
    messages = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "list_sessions", "arguments": {}}}),
    ]) + "\n"

    proc = subprocess.run(
        [sys.executable, "-m", "agenticledger.mcp_stdio"],
        input=messages, capture_output=True, text=True, timeout=30,
        env={"AGENTICLEDGER_DSN": f"sqlite:///{tmp_path}/mcp.db", "PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0, proc.stderr

    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    by_id = {r.get("id"): r for r in lines}

    # stdout carries ONLY JSON-RPC — three responses (the notification is silent)
    assert len(lines) == 3
    assert by_id[1]["result"]["serverInfo"]["name"] == "agenticledger"
    tool_names = {t["name"] for t in by_id[2]["result"]["tools"]}
    assert tool_names == {"list_sessions", "explain", "get_session", "search", "get_tool_calls",
                          "list_runs", "get_run_status"}
    # Empty fresh DB — list_sessions answers cleanly with no data
    assert by_id[3]["result"]["content"][0]["type"] == "text"


def test_stdio_transport_survives_garbage(tmp_path):
    messages = "not json at all\n" + json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "agenticledger.mcp_stdio"],
        input=messages, capture_output=True, text=True, timeout=30,
        env={"AGENTICLEDGER_DSN": f"sqlite:///{tmp_path}/mcp.db", "PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert lines[0]["error"]["code"] == -32700  # parse error reported, not fatal
    assert "tools" in lines[1]["result"]        # stream keeps working


def test_serve_loop_in_process(tmp_path, monkeypatch, capsys):
    """The same conversation, run IN-PROCESS so the loop's edge cases are
    exercised where coverage can see them: blank lines skipped, parse
    errors answered without killing the transport, tool exceptions
    contained, EOF closing the store."""
    import asyncio
    import io

    from agenticledger import mcp_stdio

    lines = [
        "",                                                    # blank — skipped
        "this is not json",                                    # parse error
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "list_sessions", "arguments": {}}}),
        json.dumps(["not", "an", "object"]),                   # wrong shape
    ]
    monkeypatch.setenv("AGENTICLEDGER_DSN", f"sqlite:///{tmp_path}/mcp.db")
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines) + "\n"))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)

    asyncio.run(mcp_stdio.serve())

    responses = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    by_id = {r.get("id"): r for r in responses}
    anon_errors = {r["error"]["code"] for r in responses if r.get("id") is None}
    assert -32700 in anon_errors                # parse error answered
    assert -32601 in anon_errors                # wrong-shape body answered too
    assert by_id[1]["result"]["serverInfo"]["name"]
    assert len(by_id[2]["result"]["tools"]) == 7
    assert by_id[3]["result"]                                  # tool ran on empty db
    # The transport survived every malformed input and exited cleanly on EOF.


def test_main_returns_zero_on_keyboard_interrupt(monkeypatch):
    from agenticledger import mcp_stdio

    def boom():
        raise KeyboardInterrupt

    monkeypatch.setattr(mcp_stdio.asyncio, "run", lambda coro: (coro.close(), boom()))
    assert mcp_stdio.main() == 0


def _run_mcp(home, cwd, *args, **env):
    from pathlib import Path

    return subprocess.run(
        [sys.executable, "-m", "agenticledger.cli", "mcp", *args], cwd=cwd,
        input="", capture_output=True, text=True, timeout=30,
        env={"HOME": str(home), "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
             "PATH": "/usr/bin:/bin", **env})


def test_cli_mcp_uses_the_home_database_from_a_project_folder(tmp_path):
    """`agenticledger mcp` ignored the config and opened ./agenticledger.db.
    It opens the home config's db, also from a folder whose own config
    file names no database."""
    state = tmp_path / ".agenticledger"
    state.mkdir()
    (state / "config.toml").write_text('[proxy]\ndb = "sqlite:///shared.db"\n')
    project = tmp_path / "project"
    project.mkdir()
    (project / "agenticledger.toml").write_text('[proxy]\nport = 8010\n')
    proc = _run_mcp(tmp_path, project)
    assert proc.returncode == 0, proc.stderr
    assert not proc.stdout
    assert f"database: sqlite:///{(state / 'shared.db').resolve()}" in proc.stderr
    assert proc.stderr.count("\n") == 1   # the one line that names the database
    assert (state / "shared.db").is_file()
    assert not list(project.glob("*.db"))


def test_cli_mcp_honours_a_project_database_and_the_shell(tmp_path):
    state = tmp_path / ".agenticledger"
    state.mkdir()
    (state / "config.toml").write_text('[proxy]\ndb = "sqlite:///shared.db"\n')
    project = tmp_path / "project"
    project.mkdir()
    (project / "agenticledger.toml").write_text('[proxy]\ndb = "sqlite:///own.db"\n')
    assert _run_mcp(tmp_path, project).returncode == 0
    assert (project / "own.db").is_file()
    # A relative path in the shell means the current folder.
    assert _run_mcp(tmp_path, project, AGENTICLEDGER_DSN="sqlite:///shell.db").returncode == 0
    assert (project / "shell.db").is_file()
    assert not list(state.glob("*.db"))


def test_cli_mcp_follows_a_named_instance(tmp_path):
    state = tmp_path / ".agenticledger"
    demo = state / "instances" / "demo"
    demo.mkdir(parents=True)
    (state / "config.toml").write_text('[proxy]\ndb = "sqlite:///shared.db"\n')
    proc = _run_mcp(tmp_path, tmp_path, "--name", "demo")
    assert proc.returncode == 0, proc.stderr
    assert (demo / "agenticledger.db").is_file()
    assert not (state / "shared.db").exists()

    missing = _run_mcp(tmp_path, tmp_path, "--name", "nope")
    assert missing.returncode != 0
    assert "No instance named 'nope'" in missing.stderr
    assert not (state / "instances" / "nope").exists()


def test_cli_mcp_named_instance_yields_to_a_shell_database(tmp_path):
    """Like `start --name`: a database set for this one command wins over
    the instance's own."""
    state = tmp_path / ".agenticledger"
    demo = state / "instances" / "demo"
    demo.mkdir(parents=True)
    proc = _run_mcp(tmp_path, tmp_path, "--name", "demo", AGENTICLEDGER_DSN="sqlite:///shell.db")
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "shell.db").is_file()
    assert not (demo / "agenticledger.db").exists()


def test_mcp_never_prints_database_credentials(monkeypatch, capsys):
    import asyncio
    import io

    from agenticledger import mcp_stdio

    class _Store:
        async def close(self):
            pass

    async def connect(dsn):
        return _Store()

    monkeypatch.setenv("AGENTICLEDGER_DSN", "postgresql://ledger:hunter2@db.internal/ledger")
    monkeypatch.setattr(mcp_stdio.Store, "connect", connect)
    monkeypatch.setattr(mcp_stdio.sys, "stdin", io.StringIO(""))
    asyncio.run(mcp_stdio.serve())
    err = capsys.readouterr().err
    assert "database: PostgreSQL" in err
    assert "hunter2" not in err and "db.internal" not in err
