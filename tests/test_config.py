"""agenticledger.toml: one file instead of nine env vars (#48), and the
background service commands around it (#49)."""

import os
import sys

import pytest

from agenticledger import config
from agenticledger.config import (
    TEMPLATE,
    apply_config,
    find_config,
    get_value,
    init_config,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_db_note", None)
    monkeypatch.setattr(config, "_db_origin", None)
    """Empty temp cwd, no AGENTICLEDGER_* before OR after — apply_config
    writes os.environ directly, so restore everything ourselves rather than
    relying on monkeypatch (which only tracks its own changes)."""
    monkeypatch.setattr(config, "applied_from_file", set())
    monkeypatch.setattr(config, "loaded_path", None)
    monkeypatch.setattr(config, "load_attempted", False)
    saved = {k: v for k, v in os.environ.items() if k.startswith("AGENTICLEDGER_")}
    for name in saved:
        monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    yield
    for name in [k for k in os.environ if k.startswith("AGENTICLEDGER_")]:
        del os.environ[name]
    os.environ.update(saved)


def test_config_file_fills_the_environment(tmp_path):
    (tmp_path / "agenticledger.toml").write_text("""
[proxy]
port = 8123
upstream_url = "https://api.anthropic.com"

[budgets]
daily = 25.0

[keys]
api_key = "from-file"

[replay]
openai_url = "http://localhost:1234"
openai_key = "lm-studio"

[policy]
allow_models = ["claude-*", "gpt-4o"]
deny_providers = "bedrock"

[env]
AGENTICLEDGER_RETENTION_DAYS = "30"
""")
    used = apply_config()
    assert used is not None and used.name == "agenticledger.toml"
    # A TOML list becomes the comma form the env has always taken.
    assert os.environ["AGENTICLEDGER_ALLOW_MODELS"] == "claude-*,gpt-4o"
    assert os.environ["AGENTICLEDGER_DENY_PROVIDERS"] == "bedrock"
    assert os.environ["AGENTICLEDGER_PORT"] == "8123"
    assert os.environ["AGENTICLEDGER_UPSTREAM_URL"] == "https://api.anthropic.com"
    assert os.environ["AGENTICLEDGER_BUDGET_DAILY"] == "25.0"
    assert os.environ["AGENTICLEDGER_API_KEY"] == "from-file"
    assert os.environ["AGENTICLEDGER_REPLAY_OPENAI_KEY"] == "lm-studio"
    assert os.environ["AGENTICLEDGER_RETENTION_DAYS"] == "30"


def test_environment_always_wins_over_the_file(tmp_path, monkeypatch):
    (tmp_path / "agenticledger.toml").write_text('[proxy]\nport = 8123\n')
    monkeypatch.setenv("AGENTICLEDGER_PORT", "9000")
    apply_config()
    assert os.environ["AGENTICLEDGER_PORT"] == "9000"


@pytest.mark.parametrize("background", [False, True])
def test_restart_refreshes_file_values_but_preserves_shell_overrides(tmp_path, monkeypatch, background):
    from agenticledger import service
    from agenticledger.proxy import app

    def boot(env):
        monkeypatch.setattr(os, "environ", dict(env))
        config.applied_from_file.clear()
        apply_config()

    settings = tmp_path / "agenticledger.toml"
    settings.write_text("[budgets]\ndaily = 25\nsession = 10\nuser = 15\n")
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setenv("AGENTICLEDGER_BUDGET_USER", "12")
    monkeypatch.setattr(service, "PID_FILE", tmp_path / "proxy.pid")
    monkeypatch.setattr(os, "execve", lambda exe, argv, env: boot(env))
    boot(service._child_env() if background else os.environ)
    assert config.applied_from_file == {"AGENTICLEDGER_BUDGET_DAILY", "AGENTICLEDGER_BUDGET_SESSION"}
    settings.write_text('[proxy]\ndb = "sqlite:///custom.db"\n[budgets]\ndaily = 5\nuser = 2\n')
    app._reexec()
    assert os.environ["AGENTICLEDGER_BUDGET_DAILY"] == "5"
    assert "AGENTICLEDGER_BUDGET_SESSION" not in os.environ
    assert os.environ["AGENTICLEDGER_BUDGET_USER"] == "12"
    assert os.environ["AGENTICLEDGER_DSN"] == f"sqlite:///{tmp_path / 'custom.db'}"
    assert config.applied_from_file == {"AGENTICLEDGER_BUDGET_DAILY", "AGENTICLEDGER_DSN"}
    settings.unlink()
    app._reexec()
    assert "AGENTICLEDGER_BUDGET_DAILY" not in os.environ
    assert os.environ["AGENTICLEDGER_BUDGET_USER"] == "12"
    if background:
        assert os.environ["AGENTICLEDGER_DSN"] == f"sqlite:///{tmp_path / 'agenticledger.db'}"
    else:
        assert "AGENTICLEDGER_DSN" not in os.environ


def test_restart_keeps_named_instance_database(tmp_path, monkeypatch):
    from agenticledger import service

    settings = tmp_path / "agenticledger.toml"
    settings.write_text('[proxy]\ndb = "sqlite:///everyday.db"\n')
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setattr(service, "INSTANCE", "demo")
    monkeypatch.setattr(service, "_EXPLICIT_DSN", None)
    monkeypatch.setattr(service, "PID_FILE", tmp_path / "demo" / "proxy.pid")
    monkeypatch.setattr(os, "environ", service._child_env())
    config.applied_from_file.clear()
    apply_config()
    settings.write_text('[proxy]\ndb = "sqlite:///updated.db"\n')
    assert config.restart_environment()["AGENTICLEDGER_DSN"] == (
        f"sqlite:///{tmp_path / 'demo' / 'agenticledger.db'}"
    )


def test_unknown_and_non_ledger_keys_are_ignored(tmp_path):
    (tmp_path / "agenticledger.toml").write_text("""
[proxy]
warp_speed = true

[env]
PATH = "/tmp/evil"
""")
    apply_config()
    assert "AGENTICLEDGER_WARP_SPEED" not in os.environ
    assert os.environ.get("PATH") != "/tmp/evil"  # [env] is AGENTICLEDGER_* only


def test_explicit_config_env_var_points_elsewhere(tmp_path, monkeypatch):
    other = tmp_path / "elsewhere.toml"
    other.write_text('[proxy]\nport = 8777\n')
    monkeypatch.setenv("AGENTICLEDGER_CONFIG", str(other))
    assert apply_config() == other
    assert os.environ["AGENTICLEDGER_PORT"] == "8777"


def test_no_config_file_is_fine():
    assert find_config() is None or find_config().name == "config.toml"
    # apply_config on a machine with only the home-dir fallback must not raise.
    apply_config()


def test_init_writes_template_once(tmp_path):
    target = init_config(str(tmp_path / "agenticledger.toml"))
    assert target.read_text() == TEMPLATE
    if os.name == "posix":
        assert oct(target.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(SystemExit):
        init_config(str(target))


def test_template_itself_parses_and_applies(tmp_path):
    """The file we hand users must load cleanly, before and after edits."""
    init_config(str(tmp_path / "agenticledger.toml"))
    assert apply_config() is not None  # all-commented template = valid, no-op
    (tmp_path / "agenticledger.toml").write_text(
        TEMPLATE.replace("# port = 8000", "port = 8042"))
    apply_config()
    assert os.environ["AGENTICLEDGER_PORT"] == "8042"


def test_key_file_paths_expand_home(tmp_path):
    (tmp_path / "agenticledger.toml").write_text(
        '[keys]\napi_key_file = "~/.agenticledger/api.key"\n')
    apply_config()
    assert os.environ["AGENTICLEDGER_API_KEY_FILE"].startswith(os.path.expanduser("~"))
    assert "~" not in os.environ["AGENTICLEDGER_API_KEY_FILE"]


@pytest.mark.skipif(os.name != "posix", reason="daemonization is POSIX-only in tests")
def test_service_start_status_stop_roundtrip(tmp_path, monkeypatch):
    """The whole premium-ops promise: start detaches, status answers, stop
    kills. With no db configured anywhere, the database must land in the
    state dir (absolute), not in whatever directory start was run from."""
    import socket

    from agenticledger import service

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "agenticledger.toml").write_text(f'[proxy]\nport = {port}\n')
    monkeypatch.setattr(service, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(service, "PID_FILE", tmp_path / "state" / "proxy.pid")
    monkeypatch.setattr(service, "LOG_FILE", tmp_path / "state" / "proxy.log")
    monkeypatch.setattr(service, "CONFIG_STATE_FILE", tmp_path / "state" / "proxy.config")

    assert service.status() == 3  # stopped
    assert service.start() == 0
    try:
        assert service.status() == 0
        assert service.start() == 0  # idempotent: already running
        assert service.logs(lines=5) == 0
        assert (tmp_path / "state" / "agenticledger.db").is_file()
        assert not (tmp_path / "agenticledger.db").exists()  # nothing in cwd
        # start recorded which config file the proxy read, absolute.
        recorded = (tmp_path / "state" / "proxy.config").read_text().strip()
        assert recorded == str((tmp_path / "agenticledger.toml").resolve())
        assert service.running_proxy_config() == (True, (tmp_path / "agenticledger.toml").resolve())
    finally:
        assert service.stop() == 0
    assert service.status() == 3
    assert service.stop() == 0  # idempotent: already stopped


def test_service_pins_default_db_to_the_state_dir(tmp_path, monkeypatch):
    """A relative default db + inherited cwd meant the data moved with the
    directory `start` was run from; a restart elsewhere looked like data
    loss. The service pins the default to an absolute path instead."""
    from agenticledger import service

    # Immunity to the machine running the suite: ambient env, the real
    # home config, and cwd contents must not reach the assertions.
    monkeypatch.delenv("AGENTICLEDGER_DSN", raising=False)
    (tmp_path / "empty.toml").write_text("")
    monkeypatch.setenv("AGENTICLEDGER_CONFIG", str(tmp_path / "empty.toml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(service, "STATE_DIR", tmp_path / "state")
    # The default db derives from the pidfile's home (named instances move
    # both together, #108) — keep them siblings here as they are in prod.
    monkeypatch.setattr(service, "PID_FILE", tmp_path / "state" / "proxy.pid")
    dsn = service._child_env()["AGENTICLEDGER_DSN"]
    assert dsn == f"sqlite:///{tmp_path / 'state' / 'agenticledger.db'}"
    # The path part is absolute once the store parses the URL.
    assert os.path.isabs(dsn.split("sqlite:///", 1)[1])


def test_service_default_db_yields_to_explicit_env(tmp_path, monkeypatch):
    """A relative path typed in the shell means the folder the command runs
    in. `start` settles it there, so the proxy gets an absolute path."""
    from agenticledger import service

    monkeypatch.setenv("AGENTICLEDGER_DSN", "sqlite:///explicit.db")
    assert service._child_env()["AGENTICLEDGER_DSN"] == f"sqlite:///{tmp_path / 'explicit.db'}"


def test_service_default_db_yields_to_the_config_file(tmp_path):
    from agenticledger import service

    (tmp_path / "agenticledger.toml").write_text('[proxy]\ndb = "sqlite:///from-file.db"\n')
    assert service._child_env()["AGENTICLEDGER_DSN"] == f"sqlite:///{tmp_path / 'from-file.db'}"


def test_service_notes_a_stranded_db_in_cwd(tmp_path, monkeypatch, capsys):
    """An agenticledger.db sitting in cwd used to BE the database; now the
    service ignores it. Say so, and say how to keep it, instead of leaving
    the user staring at an empty dashboard."""
    from agenticledger import service

    monkeypatch.delenv("AGENTICLEDGER_DSN", raising=False)
    (tmp_path / "empty.toml").write_text("")
    monkeypatch.setenv("AGENTICLEDGER_CONFIG", str(tmp_path / "empty.toml"))
    monkeypatch.chdir(tmp_path)  # the stray check reads cwd; make it ours
    (tmp_path / "agenticledger.db").write_text("")
    monkeypatch.setattr(service, "STATE_DIR", tmp_path / "state")
    service._child_env()
    err = capsys.readouterr().err
    assert "agenticledger.db" in err and "no longer" in err
    assert "AGENTICLEDGER_DSN" in err  # the way out is named, not implied

    # With a db configured, the note would be wrong; it must stay quiet.
    monkeypatch.setenv("AGENTICLEDGER_DSN", "sqlite:///explicit.db")
    service._child_env()
    assert capsys.readouterr().err == ""


def test_cli_wires_the_subcommands(tmp_path, capsys):
    from agenticledger.cli import main

    assert main(["init", "--path", str(tmp_path / "c.toml")]) == 0
    assert "agenticledger start" in capsys.readouterr().out
    assert (tmp_path / "c.toml").is_file()


# The proxy fixture used across the suite sets env directly; make sure the
# _clean_env fixture here didn't leak into other files via import order.
assert "proxy" not in dir(sys.modules[__name__])


def test_settings_page_is_admin_only_and_masks_secrets(proxy, monkeypatch, tmp_path):
    """#50: read-only settings — admin sees what's running, never the secrets."""
    (tmp_path / "agenticledger.toml").write_text("[budgets]\ndaily = 25.0\n")
    apply_config()
    monkeypatch.setenv("AGENTICLEDGER_API_KEY", "master-key")
    client = proxy(budget_daily=25.0)
    master = {"x-agenticledger-api-key": "master-key"}

    assert client.get("/api/settings").status_code == 401
    viewer = client.post("/api/tokens", json={"name": "v", "role": "viewer"},
                         headers=master).json()["token"]
    assert client.get("/api/settings",
                      headers={"Authorization": f"Bearer {viewer}"}).status_code == 403

    body = client.get("/api/settings", headers=master).json()
    rows = {(r["section"], r["label"]): r for r in body["rows"]}
    # The config-file row shows the full path of the file this process
    # loaded — a bare relative name let two shells mean two different files.
    assert rows[("Proxy", "config file")]["value"] == str(
        (tmp_path / "agenticledger.toml").resolve())
    assert rows[("Access", "dashboard key")]["value"] == "set (hidden)"
    assert "master-key" not in str(body)
    assert rows[("Budgets", "daily (whole ledger)")]["value"] == "25.0"
    assert rows[("Budgets", "daily (whole ledger)")]["source"] == "file"
    assert "OPEN RELAY" in rows[("Access", "ingest key (relay)")]["value"]
    # The page explains itself: plain words + where to set it (#50 follow-up).
    upstream = rows[("Proxy", "upstream")]
    assert "forwarded" in upstream["means"]
    assert "[proxy] upstream_url" in upstream["set_with"]
    assert "AGENTICLEDGER_UPSTREAM_URL" in upstream["set_with"]
    assert all(r["means"] for r in body["rows"])


def test_config_set_get_unset_roundtrip(tmp_path):
    """`agenticledger config set` edits the file in place, reusing the
    template's own commented line instead of duplicating the key."""
    from agenticledger.cli import main

    target = tmp_path / "agenticledger.toml"
    init_config(str(target))
    assert main(["config", "set", "proxy.upstream_url", "https://api.anthropic.com"]) == 0
    text = target.read_text()
    assert text.count("upstream_url") == 1          # reused the commented line
    assert 'upstream_url = "https://api.anthropic.com"' in text
    assert "# Uncomment what you need" in text      # comments survived
    assert get_value("proxy.upstream_url") == "https://api.anthropic.com"

    # Numbers and booleans land unquoted so TOML types stay right.
    main(["config", "set", "budgets.daily", "25"])
    assert apply_config() and os.environ["AGENTICLEDGER_BUDGET_DAILY"] == "25"

    assert main(["config", "unset", "proxy.upstream_url"]) == 0
    assert get_value("proxy.upstream_url") is None


def test_config_rejects_unknown_keys_with_a_useful_message(tmp_path):
    from agenticledger.cli import main

    init_config(str(tmp_path / "agenticledger.toml"))
    for bad in ("upstream_url", "proxy.warp_speed", "nonsense.key"):
        with pytest.raises(SystemExit) as exc:
            main(["config", "set", bad, "x"])
        assert "Known" in str(exc.value) or "section.key" in str(exc.value)


def test_config_set_creates_the_home_file_when_missing(tmp_path, monkeypatch, capsys):
    """With no config file anywhere, `config set` used to create
    ./agenticledger.toml, which brought cwd-dependence back: a later
    `config set` or service start from another folder resolved a different
    file (observed live on 0.8.2). The new file now lands at
    ~/.agenticledger/config.toml, the path every directory falls back to."""
    from agenticledger.cli import main

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    workdir = tmp_path / "project"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    assert main(["config", "set", "proxy.port", "9001"]) == 0
    created = home / ".agenticledger" / "config.toml"
    assert created.is_file()
    assert not (workdir / "agenticledger.toml").exists()  # nothing in cwd
    assert get_value("proxy.port") == "9001"
    # The output names the file with its full path, so the operator can see
    # exactly where the setting landed.
    assert str(created.resolve()) in capsys.readouterr().out


def test_config_set_still_edits_an_existing_local_file(tmp_path, monkeypatch):
    """An agenticledger.toml already sitting in the current directory is an
    explicit choice; `config set` keeps editing it instead of starting a
    second file in the home directory."""
    from agenticledger.cli import main

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    local = tmp_path / "agenticledger.toml"
    init_config(str(local))

    assert main(["config", "set", "proxy.port", "9002"]) == 0
    assert "port = 9002" in local.read_text()
    assert not (home / ".agenticledger" / "config.toml").exists()


def test_config_commands_name_the_file_with_its_full_path(tmp_path, capsys):
    """A bare "agenticledger.toml:" in output let a budget get set via one
    directory's file and unset via another's while the operator believed
    both hit the same file. Every config command now prints the full path."""
    from agenticledger.cli import main

    resolved = str((tmp_path / "agenticledger.toml").resolve())
    init_config(str(tmp_path / "agenticledger.toml"))
    capsys.readouterr()

    assert main(["config", "set", "budgets.daily", "0.01"]) == 0
    assert capsys.readouterr().out.startswith(f"{resolved}: budgets.daily = 0.01")

    assert main(["config", "get", "budgets.daily"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "0.01"     # stdout stays script-friendly
    assert resolved in captured.err           # the file is named on stderr

    assert main(["config", "get", "proxy.port"]) == 0
    assert resolved in capsys.readouterr().out  # "(not set in <full path>)"

    assert main(["config", "unset", "budgets.daily"]) == 0
    assert capsys.readouterr().out.startswith(f"{resolved}: budgets.daily (unset)")

    assert main(["config", "path"]) == 0
    assert capsys.readouterr().out.strip() == resolved


def test_config_set_warns_when_the_running_proxy_loaded_another_file(
        tmp_path, monkeypatch, capsys):
    """The trap this closes: the running proxy loaded one file, the edit
    landed in another, and nothing said so — the budget wall stayed up
    while the operator believed it was lifted."""
    from agenticledger import service
    from agenticledger.cli import main

    edited = (tmp_path / "agenticledger.toml").resolve()
    other = (tmp_path / "elsewhere" / "agenticledger.toml").resolve()
    other.parent.mkdir()
    init_config(str(edited))
    init_config(str(other))
    monkeypatch.setattr(service, "CONFIG_STATE_FILE", tmp_path / "state" / "proxy.config")
    monkeypatch.setattr(service, "_read_pid", lambda: 12345)
    monkeypatch.setattr(service, "_alive", lambda pid: True)
    service.CONFIG_STATE_FILE.parent.mkdir()

    # Proxy loaded a different file than the one this edit touches.
    service.CONFIG_STATE_FILE.write_text(str(other))
    assert main(["config", "set", "budgets.daily", "1"]) == 0
    out = capsys.readouterr().out
    assert "Warning" in out and str(other) in out

    # Proxy started without any config file.
    service.CONFIG_STATE_FILE.write_text("")
    assert main(["config", "set", "budgets.daily", "2"]) == 0
    assert "Warning" in capsys.readouterr().out

    # Editing the very file the proxy loaded: no warning.
    service.CONFIG_STATE_FILE.write_text(str(edited))
    assert main(["config", "set", "budgets.daily", "3"]) == 0
    assert "Warning" not in capsys.readouterr().out

    # No proxy running: no warning either.
    monkeypatch.setattr(service, "_alive", lambda pid: False)
    service.CONFIG_STATE_FILE.write_text(str(other))
    assert main(["config", "unset", "budgets.daily"]) == 0
    assert "Warning" not in capsys.readouterr().out


def test_tls_cert_generation_is_idempotent(tmp_path):
    """#118: the dashboard certificate is generated once and reused; a
    certificate that changes every restart means a warning every restart."""
    import shutil

    import pytest as _pytest

    from agenticledger.tls import ensure_cert
    if not shutil.which("openssl"):
        _pytest.skip("openssl not available")
    cert, key = ensure_cert(tmp_path, "192.168.1.50")
    assert cert.exists() and key.exists()
    assert oct(key.stat().st_mode & 0o777) == "0o600"
    first = cert.read_bytes()
    cert2, _ = ensure_cert(tmp_path, "192.168.1.50")
    assert cert2.read_bytes() == first   # reused, not regenerated


@pytest.mark.skipif(os.name != "posix", reason="daemonization is POSIX-only in tests")
def test_tls_listener_serves_the_dashboard_beside_plain_http(tmp_path, monkeypatch):
    """#118 end to end: AGENTICLEDGER_TLS=1 adds a self-signed https door
    for the dashboard while the agent port stays plain http."""
    import shutil
    import socket

    import httpx2 as httpx

    from agenticledger import service
    if not shutil.which("openssl"):
        pytest.skip("openssl not available")
    ports = []
    for _ in range(2):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENTICLEDGER_PORT", str(ports[0]))
    monkeypatch.setenv("AGENTICLEDGER_TLS", "1")
    monkeypatch.setenv("AGENTICLEDGER_TLS_PORT", str(ports[1]))
    monkeypatch.setattr(service, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(service, "PID_FILE", tmp_path / "state" / "proxy.pid")
    monkeypatch.setattr(service, "LOG_FILE", tmp_path / "state" / "proxy.log")
    monkeypatch.setattr(service, "CONFIG_STATE_FILE", tmp_path / "state" / "proxy.config")
    assert service.start() == 0
    try:
        assert (tmp_path / "state" / "tls.port").read_text().strip() == str(ports[1])
        plain = httpx.get(f"http://127.0.0.1:{ports[0]}/health", timeout=5)
        assert plain.status_code == 200
        secure = httpx.get(f"https://127.0.0.1:{ports[1]}/health", timeout=5, verify=False)
        assert secure.status_code == 200
        assert secure.json()["status"] == "ok"
        with httpx.Client(base_url=f"https://127.0.0.1:{ports[1]}", timeout=5, verify=False) as browser:
            assert browser.get("/api/stop").is_success
            assert browser.post("/v1/logs", json={}).status_code == 404
            assert browser.get("/api/unknown").status_code == 404
            assert browser.post("/api/stop").is_success
            assert httpx.get(f"http://127.0.0.1:{ports[0]}/health", timeout=5).json()["calls_stopped"]
    finally:
        assert service.stop() == 0


def test_missing_explicit_config_never_falls_back(tmp_path, monkeypatch):
    (tmp_path / "agenticledger.toml").write_text("[budgets]\ndaily = 100")
    monkeypatch.setenv("AGENTICLEDGER_CONFIG", str(tmp_path / "absent.toml"))
    with pytest.raises(SystemExit, match="does not exist"):
        apply_config()


def _home_config(text):
    from pathlib import Path

    state = Path.home() / ".agenticledger"
    state.mkdir(exist_ok=True)
    (state / "config.toml").write_text(text)
    return state


def _all_output(capsys, caplog):
    captured = capsys.readouterr()
    return captured.out + captured.err + caplog.text


def test_project_file_keeps_its_settings_and_borrows_the_home_database(tmp_path, capsys, caplog):
    """The original bug: a project file that sets no db dropped the home
    config's db and the ledger opened an empty default. The project file
    still supplies every other setting; only the database falls through."""
    from agenticledger import service

    state = _home_config('[proxy]\ndb = "sqlite:////data/everyday.db"\nport = 8000\n'
                         '[budgets]\ndaily = 9\n')
    local = tmp_path / "agenticledger.toml"
    local.write_text('[proxy]\nupstream_url = "https://api.anthropic.com"\nport = 8010\n')

    assert apply_config() == local.resolve()
    assert os.environ["AGENTICLEDGER_UPSTREAM_URL"] == "https://api.anthropic.com"
    assert os.environ["AGENTICLEDGER_PORT"] == "8010"
    assert "AGENTICLEDGER_BUDGET_DAILY" not in os.environ   # home settings stay home
    assert config.database_dsn() == "sqlite:////data/everyday.db"
    env = service._child_env()
    assert env["AGENTICLEDGER_DSN"] == "sqlite:////data/everyday.db"
    assert env["AGENTICLEDGER_UPSTREAM_URL"] == "https://api.anthropic.com"
    assert config.restart_environment()["AGENTICLEDGER_DSN"] == "sqlite:////data/everyday.db"
    # Nothing is wrong here, so nothing is said.
    assert _all_output(capsys, caplog) == ""
    assert not list(state.glob("*.db")) and not list(tmp_path.glob("*.db"))


def test_project_file_with_its_own_database_is_honoured(tmp_path):
    from agenticledger import service

    _home_config('[proxy]\ndb = "sqlite:////data/everyday.db"\n')
    (tmp_path / "agenticledger.toml").write_text('[proxy]\ndb = "sqlite:////data/project.db"\n')
    assert service._child_env()["AGENTICLEDGER_DSN"] == "sqlite:////data/project.db"
    assert config.database_dsn() == "sqlite:////data/project.db"


def test_shell_database_wins_over_both_files(tmp_path, monkeypatch):
    _home_config('[proxy]\ndb = "sqlite:////data/everyday.db"\n')
    (tmp_path / "agenticledger.toml").write_text('[proxy]\nport = 8010\n')
    monkeypatch.setenv("AGENTICLEDGER_DSN", "sqlite:////data/shell.db")
    apply_config()
    assert config.database_dsn() == "sqlite:////data/shell.db"
    assert "AGENTICLEDGER_DSN" not in config.applied_from_file


def test_named_instance_from_a_project_folder_keeps_project_settings(tmp_path, monkeypatch):
    """With a home config present, an instance started from a project folder
    lost the project's upstream. It reads the project file and keeps its
    own database."""
    from agenticledger import service

    state = _home_config('[proxy]\ndb = "sqlite:////data/everyday.db"\nport = 8000\n')
    (tmp_path / "agenticledger.toml").write_text(
        '[proxy]\nupstream_url = "https://api.anthropic.com"\n')
    monkeypatch.setattr(service, "INSTANCE", "demo")
    monkeypatch.setattr(service, "_EXPLICIT_DSN", None)
    monkeypatch.setattr(service, "PID_FILE", state / "instances" / "demo" / "proxy.pid")
    env = service._child_env()
    assert env["AGENTICLEDGER_UPSTREAM_URL"] == "https://api.anthropic.com"
    assert env["AGENTICLEDGER_DSN"] == f"sqlite:///{state / 'instances' / 'demo' / 'agenticledger.db'}"
    assert env["AGENTICLEDGER_INSTANCE"] == "demo"


def test_config_commands_act_on_the_project_file_when_a_home_file_exists(tmp_path, capsys):
    """`config set`, `config unset`, `config path` and `init` in a project
    folder touch the project's file, never the everyday ledger's."""
    from agenticledger.cli import main

    state = _home_config('[proxy]\nport = 8000\n')
    before = (state / "config.toml").read_text()
    local = (tmp_path / "agenticledger.toml").resolve()

    assert main(["init"]) == 0
    assert local.is_file()
    capsys.readouterr()
    assert main(["config", "path"]) == 0
    assert capsys.readouterr().out.strip() == str(local)
    assert main(["config", "set", "budgets.daily", "7"]) == 0
    assert capsys.readouterr().out.startswith(f"{local}: budgets.daily = 7")
    assert "daily = 7" in local.read_text()
    assert main(["config", "unset", "budgets.daily"]) == 0
    assert capsys.readouterr().out.startswith(f"{local}: budgets.daily (unset)")
    assert "# daily = 7" in local.read_text()
    assert (state / "config.toml").read_text() == before


def test_relative_database_in_a_config_file_belongs_to_that_file(tmp_path, monkeypatch, capsys, caplog):
    """The same file is chosen from every folder, and a valid relative
    setting is not worth a warning."""
    from agenticledger import service

    state = _home_config('[proxy]\ndb = "sqlite:///ledger.db"\n')
    expected = f"sqlite:///{state / 'ledger.db'}"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for folder in (tmp_path, elsewhere, state):
        monkeypatch.chdir(folder)
        monkeypatch.delenv("AGENTICLEDGER_DSN", raising=False)
        config.applied_from_file.clear()
        assert service._child_env()["AGENTICLEDGER_DSN"] == expected
        assert config.restart_environment()["AGENTICLEDGER_DSN"] == expected
        apply_config()
        assert config.database_dsn() == expected
    assert _all_output(capsys, caplog) == ""


@pytest.mark.parametrize("pinned_exists", [False, True])
def test_existing_database_is_never_left_for_another_file(
        tmp_path, monkeypatch, capsys, caplog, pinned_exists):
    """Upgrade safety. Older versions resolved a relative db against the
    folder `start` ran in. A database that exists there is the one in use:
    it is kept, and the user gets the exact command that pins it."""
    from agenticledger import service

    state = _home_config('[proxy]\ndb = "sqlite:///agenticledger.db"\n')
    (tmp_path / "agenticledger.db").write_text("history")
    if pinned_exists:
        (state / "agenticledger.db").write_text("")
    kept = f"sqlite:///{tmp_path / 'agenticledger.db'}"

    service._port()                       # `start` loads the config more than once
    env = service._child_env()
    assert env["AGENTICLEDGER_DSN"] == kept
    said = _all_output(capsys, caplog)
    assert said.count(f"agenticledger config set proxy.db {kept}") == 1
    assert said.count("\n") == 1          # one line, once
    assert ("also exists and is not in use" in said) is pinned_exists

    # The spawned proxy, and a dashboard restart of it, keep that file and
    # do not repeat the note.
    monkeypatch.setattr(os, "environ", dict(env))
    config.applied_from_file.clear()
    apply_config()
    assert config.database_dsn() == kept
    assert config.restart_environment()["AGENTICLEDGER_DSN"] == kept
    assert _all_output(capsys, caplog) == ""

    # The printed command really pins it: afterwards every folder agrees.
    from agenticledger.cli import main
    monkeypatch.setattr(os, "environ", {k: v for k, v in env.items()
                                        if not k.startswith(("AGENTICLEDGER_", "_AGENTICLEDGER_"))})
    assert main(["config", "set", "proxy.db", kept]) == 0
    monkeypatch.chdir(state)
    config.applied_from_file.clear()
    capsys.readouterr()
    caplog.clear()
    assert service._child_env()["AGENTICLEDGER_DSN"] == kept
    assert _all_output(capsys, caplog) == ""


def _stub_start(monkeypatch, service, state):
    """Let service.start() run without spawning a proxy."""
    class _Proc:
        pid = 4242

        def poll(self):
            return None

    monkeypatch.setattr(service, "STATE_DIR", state)
    monkeypatch.setattr(service, "PID_FILE", state / "proxy.pid")
    monkeypatch.setattr(service, "LOG_FILE", state / "proxy.log")
    monkeypatch.setattr(service, "CONFIG_STATE_FILE", state / "proxy.config")
    monkeypatch.setattr(service.subprocess, "Popen", lambda *a, **k: _Proc())
    monkeypatch.setattr(service.time, "sleep", lambda s: None)
    monkeypatch.setattr(service, "_health", lambda port: {"version": "t"})


def _fresh_command(monkeypatch, folder):
    """The state a new command starts with, in folder."""
    monkeypatch.chdir(folder)
    for name in [k for k in os.environ if k.startswith(("AGENTICLEDGER_", "_AGENTICLEDGER_"))]:
        monkeypatch.delenv(name)
    config.applied_from_file.clear()
    monkeypatch.setattr(config, "_db_note", None)
    monkeypatch.setattr(config, "_db_origin", None)


def test_start_names_the_database_once(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    from agenticledger import service

    state = Path.home() / ".agenticledger"
    _stub_start(monkeypatch, service, state)
    assert service.start() == 0
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.startswith("  database:")]
    assert lines == [f"  database:  sqlite:///{state / 'agenticledger.db'}"]
    assert "store" not in out


def test_every_folder_uses_the_database_the_ledger_was_started_with(
        tmp_path, monkeypatch, capsys, caplog):
    """A relative db in the home config, data in the folder `start` ran in.
    After that start, a command from any other folder, a project folder
    included, opens the same file and says so once. It used to open the
    file beside the config, which is a different and maybe empty one."""
    from agenticledger import mcp_stdio, service

    state = _home_config('[proxy]\ndb = "sqlite:///agenticledger.db"\n')
    (tmp_path / "agenticledger.db").write_text("history")
    (state / "agenticledger.db").write_text("")
    kept = f"sqlite:///{tmp_path / 'agenticledger.db'}"
    _stub_start(monkeypatch, service, state)
    assert service.start() == 0
    assert "config set proxy.db" in _all_output(capsys, caplog)
    caplog.clear()

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / "agenticledger.toml").write_text('[proxy]\nport = 8010\n')
    for folder in (elsewhere, project, state):
        for resolve in (lambda: service._child_env()["AGENTICLEDGER_DSN"],
                        lambda: (apply_config(), config.database_dsn())[1],
                        lambda: mcp_stdio._dsn(None)):
            _fresh_command(monkeypatch, folder)
            assert resolve() == kept, folder
            said = _all_output(capsys, caplog)
            caplog.clear()
            assert said.count("config set proxy.db") == 1, (folder, said)
            assert "last started with" in said
            # From a project folder `config set` would edit the project
            # file, so the command names the file that holds the setting.
            assert ("AGENTICLEDGER_CONFIG=" in said) is (folder == project)
        _fresh_command(monkeypatch, folder)
        assert config.restart_environment()["AGENTICLEDGER_DSN"] == kept

    # The record speaks only for the setting it was made for.
    (state / "config.toml").write_text('[proxy]\ndb = "sqlite:///other.db"\n')
    _fresh_command(monkeypatch, elsewhere)
    apply_config()
    assert config.database_dsn() == f"sqlite:///{state / 'other.db'}"
    assert _all_output(capsys, caplog) == ""


def test_a_start_without_a_file_database_records_nothing(tmp_path, monkeypatch):
    from pathlib import Path

    from agenticledger import service

    state = Path.home() / ".agenticledger"
    _stub_start(monkeypatch, service, state)
    monkeypatch.setenv("AGENTICLEDGER_DSN", "sqlite:///shell.db")
    assert service.start() == 0
    assert not (state / "proxy.database").exists()


def test_serve_and_mcp_say_which_existing_database_they_kept_once(tmp_path, caplog):
    """`serve` and `mcp` get the database from database_dsn(); the note
    about a kept database reaches the user there, one time."""
    _home_config('[proxy]\ndb = "sqlite:///agenticledger.db"\n')
    (tmp_path / "agenticledger.db").write_text("history")
    kept = f"sqlite:///{tmp_path / 'agenticledger.db'}"
    apply_config()
    assert config.database_dsn() == kept
    assert caplog.text.count(f"agenticledger config set proxy.db {kept}") == 1
    caplog.clear()
    assert config.database_dsn() == kept
    assert caplog.text == ""


def test_pin_command_survives_a_folder_name_with_a_space(tmp_path, monkeypatch, caplog):
    import shlex

    _home_config('[proxy]\ndb = "sqlite:///agenticledger.db"\n')
    folder = tmp_path / "my ledger"
    folder.mkdir()
    (folder / "agenticledger.db").write_text("history")
    monkeypatch.chdir(folder)
    apply_config()
    kept = config.database_dsn()
    command = caplog.text.split("run: ", 1)[1].strip()
    assert shlex.split(command) == ["agenticledger", "config", "set", "proxy.db", kept]


def test_no_usable_home_folder_still_gets_a_database(tmp_path, monkeypatch, caplog):
    """`serve` and `mcp` crashed when ~/.agenticledger could not be made
    (a service account with no home). They use this folder and say so."""
    monkeypatch.setenv("HOME", str(tmp_path / "nohome" / "deeper" / "file"))
    (tmp_path / "nohome").write_text("a file where the home folder should be")
    apply_config()
    assert config.database_dsn() == f"sqlite:///{tmp_path / 'agenticledger.db'}"
    assert "AGENTICLEDGER_DSN" in caplog.text and str(tmp_path / "agenticledger.db") in caplog.text


def _used_db(path, rows=1):
    """A ledger database with (or, rows=0, without) something recorded."""
    import sqlite3

    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE llm_calls (action_id TEXT)")
    con.execute("CREATE TABLE tool_executions (tool_call_id TEXT)")
    con.executemany("INSERT INTO llm_calls VALUES (?)", [("a",)] * rows)
    con.commit()
    con.close()


def test_a_command_that_only_reads_cannot_move_serve_off_the_project_database(tmp_path, monkeypatch, caplog):
    """`agenticledger mcp` run from another folder creates the home
    database, empty. `serve` in a folder that holds agenticledger.db used
    to switch to that empty file from then on."""
    import asyncio
    from pathlib import Path

    from agenticledger import mcp_stdio
    from agenticledger.proxy.store import Store

    project = tmp_path / "proj"
    project.mkdir()
    (project / "agenticledger.db").write_text("history")
    kept = f"sqlite:///{project / 'agenticledger.db'}"
    monkeypatch.chdir(project)
    apply_config()
    assert config.database_dsn() == kept

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    home_dsn = mcp_stdio._dsn(None)
    assert home_dsn == f"sqlite:///{Path.home() / '.agenticledger' / 'agenticledger.db'}"

    async def touch():
        store = await Store.connect(home_dsn)
        await store.close()

    asyncio.run(touch())
    assert (Path.home() / ".agenticledger" / "agenticledger.db").stat().st_size > 0

    monkeypatch.chdir(project)
    caplog.clear()
    assert config.database_dsn() == kept
    assert "Using the existing one in this folder" in caplog.text
    # Once the home database holds records it is the ledger, and both are named.
    _used_db(Path.home() / ".agenticledger" / "agenticledger.db")
    caplog.clear()
    assert config.database_dsn() == home_dsn
    assert "not in use" in caplog.text
    # A file that cannot be read as a database counts as used.
    (Path.home() / ".agenticledger" / "agenticledger.db").write_text("not a database")
    assert config.database_dsn() == home_dsn


def test_a_home_database_with_only_hook_events_counts_as_used(tmp_path, monkeypatch, caplog):
    """The no-key quick start and Claude Code hooks write agent_events and
    no model calls. That is still recorded history."""
    import sqlite3
    from pathlib import Path

    project = tmp_path / "proj"
    project.mkdir()
    (project / "agenticledger.db").write_text("history")
    home_db = Path.home() / ".agenticledger" / "agenticledger.db"
    home_db.parent.mkdir(parents=True, exist_ok=True)
    _used_db(home_db, rows=0)
    con = sqlite3.connect(home_db)
    con.execute("CREATE TABLE agent_events (id TEXT)")
    con.commit()
    monkeypatch.chdir(project)
    apply_config()
    assert config.database_dsn() == f"sqlite:///{project / 'agenticledger.db'}"
    con.execute("INSERT INTO agent_events VALUES ('e1')")
    con.commit()
    con.close()
    caplog.clear()
    assert config.database_dsn() == f"sqlite:///{home_db}"
    assert "not in use" in caplog.text


def test_a_start_from_another_folder_does_not_hide_the_usual_database(tmp_path, monkeypatch, capsys, caplog):
    """Relative db in the home config, data in the usual start folder. One
    start from some other folder settles on the file beside the config.
    Back in the usual folder every command now names both files."""
    from agenticledger import service

    state = _home_config('[proxy]\ndb = "sqlite:///agenticledger.db"\n')
    usual = tmp_path / "usual"
    other = tmp_path / "other"
    usual.mkdir()
    other.mkdir()
    (usual / "agenticledger.db").write_text("history")
    _stub_start(monkeypatch, service, state)
    _fresh_command(monkeypatch, other)
    assert service.start() == 0
    wrong = state / "agenticledger.db"
    wrong.write_text("")              # the proxy creates it
    _all_output(capsys, caplog)
    caplog.clear()

    for resolve in (lambda: service._child_env()["AGENTICLEDGER_DSN"],
                    lambda: (apply_config(), config.database_dsn())[1]):
        _fresh_command(monkeypatch, usual)
        assert resolve() == f"sqlite:///{wrong}"
        said = _all_output(capsys, caplog)
        caplog.clear()
        assert f"{usual / 'agenticledger.db'}, in this folder, also exists and is not in use" in said
        assert f"agenticledger config set proxy.db sqlite:///{usual / 'agenticledger.db'}" in said
        assert f"agenticledger config set proxy.db sqlite:///{wrong}" in said
    # Elsewhere there is nothing to say.
    _fresh_command(monkeypatch, other)
    apply_config()
    assert config.database_dsn() == f"sqlite:///{wrong}"
    assert _all_output(capsys, caplog) == ""


def test_pin_command_names_the_config_file_set_for_one_command(tmp_path, monkeypatch, caplog):
    """AGENTICLEDGER_CONFIG set inline for one command: the printed command,
    pasted later without it, must not edit the everyday config instead."""
    import shlex

    from agenticledger.cli import main

    state = _home_config(f'[proxy]\ndb = "sqlite:///{tmp_path}/everyday.db"\n')
    cfg = tmp_path / "cfg"
    work = tmp_path / "work"
    cfg.mkdir()
    work.mkdir()
    (cfg / "my.toml").write_text('[proxy]\ndb = "sqlite:///led.db"\n')
    (work / "led.db").write_text("history")
    monkeypatch.chdir(work)
    monkeypatch.setenv("AGENTICLEDGER_CONFIG", str(cfg / "my.toml"))
    apply_config()
    assert config.database_dsn() == f"sqlite:///{work / 'led.db'}"
    words = shlex.split(caplog.text.split("run: ", 1)[1].strip())
    assert words[0] == f"AGENTICLEDGER_CONFIG={cfg / 'my.toml'}"
    # Run as printed, from a shell that no longer has the variable.
    monkeypatch.delenv("AGENTICLEDGER_CONFIG")
    monkeypatch.setenv("AGENTICLEDGER_CONFIG", words[0].split("=", 1)[1])
    assert words[1] == "agenticledger" and main(words[2:]) == 0
    assert str(work / "led.db") in (cfg / "my.toml").read_text()
    assert "everyday.db" in (state / "config.toml").read_text()


def test_a_broken_home_config_says_why_it_was_read(tmp_path, monkeypatch):
    _home_config("[proxy\n")
    (tmp_path / "agenticledger.toml").write_text('[proxy]\nport = 8010\n')
    with pytest.raises(SystemExit) as stop:
        apply_config()
    assert "config.toml" in str(stop.value) and "read for its database setting" in str(stop.value)


def test_local_database_beside_a_home_one_is_offered_both_ways(tmp_path, caplog):
    from pathlib import Path

    state = Path.home() / ".agenticledger"
    state.mkdir()
    _used_db(state / "agenticledger.db")
    (tmp_path / "agenticledger.db").write_text("history")
    assert config.database_dsn() == f"sqlite:///{state / 'agenticledger.db'}"
    assert "for every folder" in caplog.text
    assert "AGENTICLEDGER_DSN=sqlite:///agenticledger.db" in caplog.text


def test_borrowed_home_database_ignores_a_same_named_file_in_the_project(tmp_path, capsys, caplog):
    """The keep-the-existing-file rule covers only the file older versions
    read. A project folder that borrows the home db gets the home file's
    own database even when the folder holds a file of the same name."""
    from agenticledger import service

    state = _home_config('[proxy]\ndb = "sqlite:///agenticledger.db"\n')
    (tmp_path / "agenticledger.toml").write_text('[proxy]\nport = 8010\n')
    (tmp_path / "agenticledger.db").write_text("an old project file")
    expected = f"sqlite:///{state / 'agenticledger.db'}"
    assert service._child_env()["AGENTICLEDGER_DSN"] == expected
    assert config.restart_environment()["AGENTICLEDGER_DSN"] == expected
    assert _all_output(capsys, caplog) == ""


def test_named_instance_is_not_told_about_a_database_it_does_not_use(tmp_path, monkeypatch, capsys, caplog):
    from agenticledger import service

    state = _home_config('[proxy]\ndb = "sqlite:///agenticledger.db"\n')
    (tmp_path / "agenticledger.db").write_text("history")
    monkeypatch.setattr(service, "INSTANCE", "demo")
    monkeypatch.setattr(service, "_EXPLICIT_DSN", None)
    monkeypatch.setattr(service, "PID_FILE", state / "instances" / "demo" / "proxy.pid")
    service._child_env()
    assert "config set proxy.db" not in _all_output(capsys, caplog)


def test_shell_database_path_is_relative_to_the_current_folder(tmp_path, monkeypatch):
    """Shell convention, as before: AGENTICLEDGER_DSN=sqlite:///demo.db is
    demo.db here, never a file inside ~/.agenticledger."""
    from pathlib import Path

    state = Path.home() / ".agenticledger"
    monkeypatch.setenv("AGENTICLEDGER_DSN", "sqlite:///agenticledger.db")
    assert config.database_dsn() == f"sqlite:///{tmp_path / 'agenticledger.db'}"
    apply_config()   # settled once: later folder changes do not move it
    monkeypatch.chdir(Path.home())
    assert config.database_dsn() == f"sqlite:///{tmp_path / 'agenticledger.db'}"
    assert not state.exists()
    for dsn in ("sqlite:///:memory:", "sqlite:////var/lib/data.db", "postgresql://a:b@host/db"):
        monkeypatch.setenv("AGENTICLEDGER_DSN", dsn)
        apply_config()
        assert config.database_dsn() == dsn
        assert "a:b" not in config.database_label(dsn)


def test_default_database_without_any_setting(tmp_path, monkeypatch, capsys, caplog):
    """No db named anywhere: `serve` and `mcp` use the file `start` uses.
    An agenticledger.db in the current folder, which older versions wrote,
    is kept while the home one does not exist, and named when it does."""
    from pathlib import Path

    state = Path.home() / ".agenticledger"
    default = f"sqlite:///{state / 'agenticledger.db'}"
    assert config.database_dsn() == default
    assert _all_output(capsys, caplog) == ""

    local = tmp_path / "agenticledger.db"
    local.write_text("history")
    assert config.database_dsn() == f"sqlite:///{local}"
    said = _all_output(capsys, caplog)
    assert said.count(f"agenticledger config set proxy.db sqlite:///{local}") == 1
    caplog.clear()

    # A home database nothing was recorded in does not displace it.
    (state / "agenticledger.db").write_text("")
    assert config.database_dsn() == f"sqlite:///{local}"
    caplog.clear()
    _used_db(state / "agenticledger.db")
    assert config.database_dsn() == default
    assert "not in use" in _all_output(capsys, caplog)
    caplog.clear()

    # Standing in the state folder, the file found IS the one in use.
    local.unlink()
    monkeypatch.chdir(state)
    assert config.database_dsn() == default
    assert _all_output(capsys, caplog) == ""


def test_service_does_not_call_its_own_database_stray(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    from agenticledger import service

    state = Path.home() / ".agenticledger"
    state.mkdir()
    (state / "agenticledger.db").write_text("")
    monkeypatch.chdir(state)
    monkeypatch.setattr(service, "PID_FILE", state / "proxy.pid")
    assert service._child_env()["AGENTICLEDGER_DSN"] == f"sqlite:///{state / 'agenticledger.db'}"
    assert capsys.readouterr().err == ""


def test_status_is_quiet_with_a_relative_home_database(tmp_path):
    """`status` printed a database warning on every run for a valid setting."""
    import subprocess
    from pathlib import Path

    state = tmp_path / ".agenticledger"
    state.mkdir()
    (state / "config.toml").write_text('[proxy]\ndb = "sqlite:///agenticledger.db"\n')
    proc = subprocess.run(
        [sys.executable, "-m", "agenticledger.cli", "status"], cwd=tmp_path,
        capture_output=True, text=True, timeout=30,
        env={"HOME": str(tmp_path), "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
             "PATH": "/usr/bin:/bin"})
    assert proc.returncode == 3
    assert proc.stdout.strip() == "Stopped."
    assert proc.stderr == ""


@pytest.mark.parametrize("setting, expected", [(None, "127.0.0.1"), ("", "127.0.0.1"), ("0.0.0.0", "0.0.0.0")])
def test_native_listener_is_loopback_unless_explicit(setting, expected, monkeypatch):
    import runpy
    from unittest.mock import Mock

    import uvicorn

    from agenticledger.proxy import cluster, listeners

    if setting is not None:
        monkeypatch.setenv("AGENTICLEDGER_HOST", setting)
    start = Mock()
    monkeypatch.setattr(uvicorn, "run", start)
    monkeypatch.setattr(listeners, "install_log_filters", lambda: None)
    monkeypatch.setattr(cluster, "serve", Mock())
    runpy.run_module("agenticledger.proxy.__main__", run_name="__main__")
    assert start.call_args.kwargs["host"] == expected
    assert cluster.serve.call_args.kwargs["dsn"] == config.database_dsn()
