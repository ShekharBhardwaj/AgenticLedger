"""Unit tests for agenticledger/cli.py — the `agenticledger run` loop runner."""

import argparse
import json
import sys
from unittest.mock import Mock

import pytest

from agenticledger import cli
from agenticledger.cli import (
    _decide_stop,
    _iteration_env,
    _pop_run_name,
    main,
    run_command,
)


def test_decide_stop_on_completion_promise():
    status = {"status": "complete", "total_cost_usd": 0.5}
    assert "promise" in _decide_stop(status, 3, 10, None)


def test_decide_stop_on_budget():
    status = {"status": "running", "total_cost_usd": 25.5}
    assert "budget" in _decide_stop(status, 3, 10, 25.0)


def test_decide_stop_on_max_iterations_even_without_status():
    assert "max iterations" in _decide_stop(None, 10, 10, None)


def test_decide_continue_when_under_all_limits():
    status = {"status": "running", "total_cost_usd": 1.0}
    assert _decide_stop(status, 3, 10, 25.0) is None


@pytest.mark.parametrize("spent", [1.0, 2.0])
def test_budget_already_reached_skips_resumed_command(tmp_path, monkeypatch, capsys, spent):
    monkeypatch.chdir(tmp_path)
    launch = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(cli.subprocess, "run", launch)
    monkeypatch.setattr(cli, "httpx", Mock())
    monkeypatch.setattr(cli, "_fetch_status", Mock(return_value={
        "iterations": 3, "total_cost_usd": spent,
    }))
    assert main(["run", "resume", "--budget", "1", "--max-iterations", "4", "--", "agent"]) == 0
    launch.assert_not_called()
    assert "budget reached" in capsys.readouterr().err
    cli.httpx.post.assert_not_called()


@pytest.mark.parametrize("responses, launches", [([401], 0), ([404, 503], 1)])
def test_budget_needs_verified_spend_before_each_launch(tmp_path, monkeypatch, responses, launches):
    monkeypatch.chdir(tmp_path)
    launch = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(cli.subprocess, "run", launch)
    monkeypatch.setattr(cli, "httpx", Mock())
    cli.httpx.get.side_effect = [Mock(status_code=code) for code in responses]
    assert main(["run", "new", "--budget", "1", "--max-iterations", "4", "--", "agent"]) == 1
    assert launch.call_count == launches


def test_iteration_env_points_clients_at_tagged_proxy_path():
    env = _iteration_env("http://localhost:8000", "night-1", 4)
    assert env["ANTHROPIC_BASE_URL"] == "http://localhost:8000/r/night-1/4"
    assert env["OPENAI_BASE_URL"] == "http://localhost:8000/r/night-1/4/v1"
    assert env["AGENTICLEDGER_RUN_ID"] == "night-1"
    assert env["AGENTICLEDGER_ITERATION"] == "4"
    # Bedrock clients read their own base-URL variable (#104).
    assert env["ANTHROPIC_BEDROCK_BASE_URL"] == "http://localhost:8000/r/night-1/4"


def test_run_loops_until_max_iterations(tmp_path):
    """With no proxy reachable, the loop still runs the command max times."""
    marker = tmp_path / "count.txt"
    cmd = [sys.executable, "-c",
           f"open(r'{marker}', 'a').write('x')"]
    args = argparse.Namespace(
        command=cmd, run_id="t-run", max_iterations=3, budget=None,
        proxy="http://127.0.0.1:1",  # nothing listens here — status stays None
        stop_on_error=False,
    )
    exit_code = run_command(args)
    assert exit_code == 0
    assert marker.read_text() == "xxx"


def test_run_stops_on_error_when_requested(tmp_path):
    marker = tmp_path / "count.txt"
    cmd = [sys.executable, "-c",
           f"open(r'{marker}', 'a').write('x'); raise SystemExit(3)"]
    args = argparse.Namespace(
        command=cmd, run_id="t-err", max_iterations=5, budget=None,
        proxy="http://127.0.0.1:1", stop_on_error=True,
    )
    exit_code = run_command(args)
    assert exit_code == 3
    assert marker.read_text() == "x"  # stopped after the first failure


def test_main_requires_subcommand():
    assert main([]) == 2


def test_main_strips_leading_dashdash(tmp_path):
    marker = tmp_path / "ran.txt"
    code = main([
        "run", "--run-id", "t-dd", "--max-iterations", "1",
        "--proxy", "http://127.0.0.1:1",
        "--", sys.executable, "-c", f"open(r'{marker}', 'w').write('y')",
    ])
    assert code == 0
    assert marker.read_text() == "y"


# --- #73: project .claude/settings.json must not steal run attribution ---
#
# Claude Code applies a project's shared settings env over the process
# environment, which erased the runner's /r/<run>/<iter> tag. The runner
# now maintains .claude/settings.local.json (higher precedence) with the
# tagged URL for the duration of the run. These tests drive run_command
# in a scratch project and read what the local-settings file said during
# each iteration — exactly what Claude Code itself would have read.

_READ_LOCAL = (
    "import json,pathlib;"
    "d=json.loads(pathlib.Path('.claude/settings.local.json').read_text());"
    "open('seen.txt','a').write(d['env']['ANTHROPIC_BASE_URL']+'\\n')"
)


def _project_with_shared_settings(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        '{"env": {"ANTHROPIC_BASE_URL": "http://localhost:8000"}}')
    return tmp_path


def _run(tmp_path, monkeypatch, iterations=2, run_id="t-attr"):
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(
        command=[sys.executable, "-c", _READ_LOCAL],
        run_id=run_id, max_iterations=iterations, budget=None,
        proxy="http://127.0.0.1:1", stop_on_error=False,
    )
    return run_command(args)


def test_runner_outranks_project_settings_with_tagged_local_settings(
        tmp_path, monkeypatch):
    _project_with_shared_settings(tmp_path)
    assert _run(tmp_path, monkeypatch) == 0
    assert (tmp_path / "seen.txt").read_text().splitlines() == [
        "http://127.0.0.1:1/r/t-attr/1",
        "http://127.0.0.1:1/r/t-attr/2",
    ]
    # Cleaned up: the run's overlay does not outlive the run.
    assert not (tmp_path / ".claude" / "settings.local.json").exists()


def test_runner_preserves_real_local_settings(tmp_path, monkeypatch):
    _project_with_shared_settings(tmp_path)
    original = '{"permissions": {"allow": ["Bash"]}, "env": {"FOO": "bar"}}'
    (tmp_path / ".claude" / "settings.local.json").write_text(original)
    assert _run(tmp_path, monkeypatch, iterations=1) == 0
    # During the run the user's own keys rode along with the tag.
    seen = (tmp_path / "seen.txt").read_text().strip()
    assert seen == "http://127.0.0.1:1/r/t-attr/1"
    # After the run the file is byte-for-byte what the user had.
    assert (tmp_path / ".claude" / "settings.local.json").read_text() == original


def test_runner_merge_keeps_user_keys_during_run(tmp_path, monkeypatch):
    _project_with_shared_settings(tmp_path)
    (tmp_path / ".claude" / "settings.local.json").write_text(
        '{"env": {"FOO": "bar"}}')
    read_all = (
        "import json,pathlib,shutil;"
        "shutil.copy('.claude/settings.local.json','during.json')"
    )
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(
        command=[sys.executable, "-c", read_all],
        run_id="t-merge", max_iterations=1, budget=None,
        proxy="http://127.0.0.1:1", stop_on_error=False,
    )
    assert run_command(args) == 0
    during = json.loads((tmp_path / "during.json").read_text())
    assert during["env"]["FOO"] == "bar"
    assert during["env"]["ANTHROPIC_BASE_URL"].endswith("/r/t-merge/1")


def test_runner_replaces_stale_overlay_from_a_crash(tmp_path, monkeypatch):
    _project_with_shared_settings(tmp_path)
    (tmp_path / ".claude" / "settings.local.json").write_text(
        '{"_agenticledger_run": true, "env": {"ANTHROPIC_BASE_URL": "http://dead/r/old/9"}}')
    assert _run(tmp_path, monkeypatch, iterations=1, run_id="t-new") == 0
    assert (tmp_path / "seen.txt").read_text().strip() == \
        "http://127.0.0.1:1/r/t-new/1"
    # The stale leftover is not mistaken for user data: it is removed.
    assert not (tmp_path / ".claude" / "settings.local.json").exists()


def test_interrupted_run_preserves_prior_local_settings(tmp_path):
    _project_with_shared_settings(tmp_path)
    local = tmp_path / ".claude" / "settings.local.json"
    original = {"env": {"ANTHROPIC_BASE_URL": "http://prior", "CUSTOM": "yes"}, "theme": "dark"}
    local.write_text(json.dumps(original))
    first = cli._ClaudeLocalSettings(tmp_path)
    first.point_at("http://ledger/r/first/1")
    first._lock.close()  # Process died, releasing its OS lock before restore().
    second = cli._ClaudeLocalSettings(tmp_path)
    second.point_at("http://ledger/r/second/1")
    second.restore()
    assert json.loads(local.read_text()) == original


def test_concurrent_runner_cannot_steal_settings_or_undo_user_edits(tmp_path):
    _project_with_shared_settings(tmp_path)
    local = tmp_path / ".claude" / "settings.local.json"
    first = cli._ClaudeLocalSettings(tmp_path)
    first.point_at("http://ledger/r/first/1")
    try:
        with pytest.raises(OSError, match="another run"):
            cli._ClaudeLocalSettings(tmp_path).point_at("http://ledger/r/second/1")
        during = json.loads(local.read_text())
        assert during["env"]["ANTHROPIC_BASE_URL"] == "http://ledger/r/first/1"
        during["env"]["CUSTOM"] = "keep"
        local.write_text(json.dumps(during))
        first.point_at("http://ledger/r/first/2")
    finally:
        first.restore()
    assert json.loads(local.read_text()) == {"env": {"CUSTOM": "keep"}}


def test_unparseable_local_settings_are_never_replaced(tmp_path):
    _project_with_shared_settings(tmp_path)
    local = tmp_path / ".claude" / "settings.local.json"
    local.write_text("invalid JSON")
    settings = cli._ClaudeLocalSettings(tmp_path)
    try:
        with pytest.raises(ValueError):
            settings.point_at("http://ledger/r/first/1")
    finally:
        settings.restore()
    assert local.read_text() == "invalid JSON"


def test_runner_leaves_projects_without_shared_settings_alone(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(
        command=[sys.executable, "-c", "pass"],
        run_id="t-none", max_iterations=1, budget=None,
        proxy="http://127.0.0.1:1", stop_on_error=False,
    )
    assert run_command(args) == 0
    assert not (tmp_path / ".claude").exists()


# --- #84/#85: readable default run ids, and reruns that continue counting ---

def test_default_run_id_is_folder_plus_timestamp(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "night shift!"
    proj.mkdir()
    monkeypatch.chdir(proj)
    args = argparse.Namespace(
        command=[sys.executable, "-c", "pass"],
        run_id=None, max_iterations=1, budget=None,
        proxy="http://127.0.0.1:1", stop_on_error=False,
    )
    assert run_command(args) == 0
    err = capsys.readouterr().err
    # Spaces and punctuation sanitized, timestamp appended, no hex soup.
    assert "starting run night-shift-" in err
    assert "run-" not in err.split("starting run ")[1].split(" ")[0]


def test_rerun_continues_iteration_numbering(tmp_path, monkeypatch):
    import agenticledger.cli as cli
    monkeypatch.chdir(tmp_path)
    # The ledger says this run already has 4 iterations recorded.
    monkeypatch.setattr(cli, "_fetch_status", lambda proxy, run_id, key: {
        "status": "running", "iterations": 4, "total_cost_usd": 0.0})
    seen = tmp_path / "seen.txt"
    args = argparse.Namespace(
        command=[sys.executable, "-c",
                 f"import os; open(r'{seen}','a').write(os.environ['AGENTICLEDGER_ITERATION']+'\\n')"],
        run_id="carry-on", max_iterations=2, budget=None,
        proxy="http://127.0.0.1:1", stop_on_error=False,
    )
    assert run_command(args) == 0
    # Execution-local loop ran twice, but the tagged iterations continue.
    assert seen.read_text().splitlines() == ["5", "6"]


def test_fresh_or_offline_run_still_starts_at_one(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen = tmp_path / "seen.txt"
    args = argparse.Namespace(
        command=[sys.executable, "-c",
                 f"import os; open(r'{seen}','a').write(os.environ['AGENTICLEDGER_ITERATION']+'\\n')"],
        run_id="fresh", max_iterations=2, budget=None,
        proxy="http://127.0.0.1:1",  # nothing listens: status is None
        stop_on_error=False,
    )
    assert run_command(args) == 0
    assert seen.read_text().splitlines() == ["1", "2"]


# --- #104: agenticledger run <name> -- <cmd> — one-word run naming ---

def test_pop_run_name_takes_bare_word_after_run():
    argv = ["run", "nightly-digest", "--", "python", "agent.py"]
    assert _pop_run_name(argv) == "nightly-digest"
    assert argv == ["run", "--", "python", "agent.py"]


def test_pop_run_name_leaves_options_and_divider_alone():
    for argv in (
        ["run", "--", "python", "agent.py"],
        ["run", "--max-iterations", "3", "--", "cmd"],
        ["status"],
        ["run"],
    ):
        before = list(argv)
        assert _pop_run_name(argv) is None
        assert argv == before


@pytest.mark.parametrize("name", [["wrappy"], ["--run-id", "wrappy"]])
def test_named_run_is_wrapper_mode(tmp_path, monkeypatch, name):
    """Either name form runs the command ONCE under that name.
    The child sees the name and the iteration in its environment."""
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "seen.txt"
    code = main([
        "run", *name, "--proxy", "http://127.0.0.1:1",
        "--", sys.executable, "-c",
        "import os; open(r'%s', 'a').write("
        "os.environ['AGENTICLEDGER_RUN_ID'] + ' ' + "
        "os.environ['AGENTICLEDGER_ITERATION'] + chr(10))" % marker,
    ])
    assert code == 0
    assert marker.read_text() == "wrappy 1\n"  # once, not the loop default


def test_named_run_still_loops_when_asked(tmp_path):
    marker = tmp_path / "count.txt"
    code = main([
        "run", "wrappy2", "--max-iterations", "2",
        "--proxy", "http://127.0.0.1:1",
        "--", sys.executable, "-c", f"open(r'{marker}', 'a').write('x')",
    ])
    assert code == 0
    assert marker.read_text() == "xx"


def test_name_given_twice_is_an_error(tmp_path, capsys):
    code = main([
        "run", "wrappy", "--run-id", "other",
        "--proxy", "http://127.0.0.1:1", "--", "true",
    ])
    assert code == 2
    assert "twice" in capsys.readouterr().err


def test_project_flag_files_the_run(tmp_path, monkeypatch):
    """--project sends a best-effort label PUT before the loop starts."""
    from agenticledger import cli as cli_mod
    puts = []
    monkeypatch.setattr(cli_mod.httpx, "put",
                        lambda url, **kw: puts.append((url, kw.get("json"))))
    code = main([
        "run", "filed-run", "--project", "alpha",
        "--proxy", "http://127.0.0.1:1",
        "--", sys.executable, "-c", "pass",
    ])
    assert code == 0
    assert puts == [("http://127.0.0.1:1/api/labels/run/filed-run",
                     {"project": "alpha"})]


def test_project_filing_failure_never_breaks_the_run(tmp_path, monkeypatch):
    from agenticledger import cli as cli_mod
    def boom(url, **kw):
        raise RuntimeError("proxy asleep")
    monkeypatch.setattr(cli_mod.httpx, "put", boom)
    code = main([
        "run", "filed-run2", "--project", "alpha",
        "--proxy", "http://127.0.0.1:1",
        "--", sys.executable, "-c", "pass",
    ])
    assert code == 0


# --- #92: agenticledger upgrade — self-upgrade with the owning Python ---

class _Result:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


def test_upgrade_uses_the_owning_interpreters_pip(monkeypatch, capsys):
    from agenticledger import cli as cli_mod
    calls = []
    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _Result(stdout="9.9.9\n")
    monkeypatch.setattr(cli_mod.subprocess, "run", fake_run)
    code = main(["upgrade"])
    assert code == 0
    assert calls[0][:4] == [sys.executable, "-m", "pip", "install"]
    assert calls[0][-1] == "agentic-ledger"
    out = capsys.readouterr().out
    assert "-> 9.9.9" in out
    assert "agenticledger stop && agenticledger start" in out


def test_upgrade_from_local_checkout(tmp_path, monkeypatch):
    from agenticledger import cli as cli_mod
    calls = []
    monkeypatch.setattr(cli_mod.subprocess, "run",
                        lambda cmd, **kw: (calls.append(cmd), _Result(stdout="x\n"))[1])
    code = main(["upgrade", "--from", str(tmp_path)])
    assert code == 0
    assert calls[0][-1] == f"agentic-ledger @ {tmp_path.as_uri()}"


def test_upgrade_refuses_missing_from_path(tmp_path, capsys):
    code = main(["upgrade", "--from", str(tmp_path / "nope")])
    assert code == 2
    assert "does not exist" in capsys.readouterr().err


def test_upgrade_names_the_manager_instead_of_fighting_it(monkeypatch, capsys):
    from agenticledger import cli as cli_mod
    monkeypatch.setattr(cli_mod.sys, "executable",
                        "/home/u/.local/pipx/venvs/agentic-ledger/bin/python")
    code = main(["upgrade"])
    assert code == 1
    assert "pipx upgrade agentic-ledger" in capsys.readouterr().err


def test_upgrade_failure_suggests_uv_fallback(monkeypatch, capsys):
    from agenticledger import cli as cli_mod
    monkeypatch.setattr(cli_mod.subprocess, "run",
                        lambda cmd, **kw: _Result(returncode=1))
    code = main(["upgrade"])
    assert code == 1
    assert "uv pip install --python" in capsys.readouterr().err


@pytest.mark.parametrize("flag,recorded,expected", [
    (None, None, "http://localhost:8123"),            # not started by `start`: the configured port
    (None, "8456", "http://localhost:8456"),          # running: the port it recorded at start
    ("http://ledger.test:9000", "8456", "http://ledger.test:9000"),
])
def test_reprice_asks_the_ledger_on_the_port_it_answers_on(monkeypatch, tmp_path, capsys, flag, recorded, expected):
    """The documented command must reach a ledger that is not on 8000."""
    import httpx2 as httpx

    from agenticledger import service

    monkeypatch.setattr(service, "apply_config", lambda *a, **k: None)
    monkeypatch.setattr(service, "PID_FILE", tmp_path / "proxy.pid")
    monkeypatch.setattr(service, "_read_pid", lambda: 4242 if recorded else None)
    monkeypatch.setattr(service, "_alive", lambda pid: pid == 4242)
    if recorded:
        (tmp_path / "proxy.port").write_text(recorded)
    monkeypatch.setenv("AGENTICLEDGER_PORT", "8123")
    monkeypatch.delenv("AGENTICLEDGER_API_KEY", raising=False)
    seen = []

    def post(url, **kwargs):
        seen.append(url)
        return httpx.Response(200, json={"repriced": 3})

    monkeypatch.setattr(cli.httpx, "post", post)
    assert cli._pricing_reprice(argparse.Namespace(proxy=flag, name=None)) == 0
    assert seen == [f"{expected}/api/pricing/reprice"]
    assert "3 calls priced" in capsys.readouterr().out
