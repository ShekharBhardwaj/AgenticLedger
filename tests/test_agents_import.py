"""Settings someone already has become [agents] settings that the ledger accepts."""
import json
import sys
from pathlib import Path

from agenticledger.cli import main
from agenticledger.config import tomllib
from agenticledger.proxy.agents import AgentGateway

SERVER = str(Path(__file__).with_name("stdio_server.py"))


def test_a_coding_agents_file(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GH", "from-the-shell")
    file = tmp_path / ".mcp.json"
    file.write_text(json.dumps({"mcpServers": {
        "My Notes": {"command": sys.executable, "args": [SERVER], "env": {"NOTES_TOKEN": "hunter2-secret", "MODE": "dev"}},
        "github": {"type": "http", "url": "https://api.example.org/mcp", "headers": {"Authorization": "Bearer ${GH}"}},
        "local": {"url": "http://127.0.0.1:9/mcp", "headers": {"X-Api-Key": "abc-secret"}},
        "old": {"type": "sse", "url": "https://old.example.org/sse"}}}))
    assert main(["agents", "import", str(file), "--agent", "coder", "--discover"]) == 0
    out, err = capsys.readouterr()
    assert "hunter2" not in out + err and "abc-secret" not in out + err and "from-the-shell" not in out + err
    settings = tomllib.loads(out)["agents"]
    assert settings["servers"]["github"] == {"url": "https://api.example.org/mcp",
                                             "key_env": "AGENTICLEDGER_AGENT_SECRET_GITHUB_KEY"}
    assert settings["servers"]["local"]["key_header"] == "X-Api-Key" and settings["servers"]["local"]["local"] is True
    assert settings["servers"]["my-notes"]["env"] == {
        "NOTES_TOKEN": "$AGENTICLEDGER_AGENT_SECRET_MY_NOTES_NOTES_TOKEN", "MODE": "dev"}
    assert "my-notes/note" in settings["identities"]["coder"]["tools"]
    assert "(the value of GH)" in err and "old: it uses the old SSE transport" in err
    for name in ("GITHUB_KEY", "LOCAL_KEY", "MY_NOTES_NOTES_TOKEN"):
        monkeypatch.setenv("AGENTICLEDGER_AGENT_SECRET_" + name, "x")
    assert AgentGateway(settings, True, True).servers["my-notes"].command[1] == SERVER


def test_no_secret_is_printed_wherever_it_is(tmp_path, capsys):
    secret = "S3cretValue0123456789"
    servers = {
        "flag": {"command": "x", "args": ["--api-key", "short1"]}, "equals": {"command": "x", "args": ["--token=short1"]},
        "header": {"command": "npx", "args": ["mcp-remote", "https://a.example", "--header", "X: short1"]},
        "dsn": {"command": "x", "args": ["postgresql://u:short1@db/x"]}, "bare": {"command": "x", "args": [secret]},
        "env": {"command": "x", "env": {"DATABASE_URL": "postgres://u:short1@db", "GITHUB_PAT": "short1", "ODD": "Short1!",
                                        "MODE": "dev"}},
        "path": {"url": f"https://a.example/s/{secret}/mcp"}, "user": {"url": "https://:short1@a.example/mcp"},
        "part": {"url": "https://a.example/mcp#short1"}}
    file = tmp_path / "m.json"
    file.write_text(json.dumps({"mcpServers": servers}))
    assert main(["agents", "import", str(file)]) == 0
    out, err = capsys.readouterr()
    assert "hort1" not in out + err and secret not in out + err
    assert list(tomllib.loads(out)["agents"]["servers"]) == ["env"] and '"MODE" = "dev"' in out
    file.write_text('{"mcpServers": {"a": {"env": {"API_KEY": "short1"} "x"}}}')
    assert main(["agents", "import", str(file)]) == 1
    assert "short1" not in capsys.readouterr().err


def test_names_that_differ_only_in_punctuation_and_comments(tmp_path, capsys):
    file = tmp_path / "mcp.json"
    file.write_text('''{
      // VS Code allows this
      "servers": {
        "my-notes": {"command": "x", "env": {"TOKEN": "one"}},
        "my_notes": {"command": "x", "env": {"TOKEN": "two"}},
        "far": {"url": "https://far.example.org/mcp", "headers": {"X-Region": "us", "Authorization": "Bearer k"}},
      }
    }''')
    assert main(["agents", "import", str(file)]) == 0
    servers = tomllib.loads(capsys.readouterr().out)["agents"]["servers"]
    assert servers["my-notes"]["env"]["TOKEN"] != servers["my_notes"]["env"]["TOKEN"]
    assert "key_header" not in servers["far"] and servers["far"]["key_env"].endswith("FAR_KEY")


def test_nothing_to_import(tmp_path, capsys):
    file = tmp_path / "x.json"
    file.write_text("{}")
    assert main(["agents", "import", str(file)]) == 1 and main(["agents", "import", str(tmp_path / "none")]) == 1
    assert main(["agents", "import", str(file), "--agent", "Not Valid"]) == 1
