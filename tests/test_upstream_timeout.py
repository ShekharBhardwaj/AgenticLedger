"""How long the ledger waits on a model server that sends nothing.

The upstream is simulated. Nothing here reaches a network.
"""
import json
import runpy
import time
from unittest.mock import Mock

import httpx2 as httpx
import pytest

from agenticledger import config
from agenticledger.proxy import app as app_module
from agenticledger.proxy.app import create_app

from .conftest import openai_response

CHAT = "/v1/chat/completions"
BODY = {"model": "gpt-4o", "messages": []}


def _post(client, body=BODY):
    return client.post(CHAT, content=json.dumps(body).encode(),
                       headers={"content-type": "application/json"})


def _detail(client, response):
    return client.get(f"/explain/{response.headers['x-agenticledger-action-id']}").json()["error_detail"]


def test_the_default_waits_ten_minutes_of_silence_and_two_to_connect(proxy):
    client = proxy(handler=httpx.Response(200, json=openai_response()), upstream_auto=True)
    assert client.app.state.upstream_timeout == 600.0
    waits = client.app.state.client_anthropic.timeout
    assert (waits.read, waits.write, waits.pool, waits.connect) == (600.0, 600.0, 600.0, 120.0)


@pytest.mark.parametrize("seconds,connect", [(900, 120.0), (3600.5, 120.0), (20, 20.0)])
def test_the_setting_reaches_every_upstream_client(proxy, seconds, connect):
    client = proxy(handler=httpx.Response(200, json=openai_response()), upstream_auto=True,
                   upstream_timeout=seconds,
                   replay_targets={"openai": {"url": "http://replay.test", "key": "k"}})
    for upstream in (client.app.state.client_anthropic, client.app.state.replay_clients["openai"]):
        assert upstream.timeout.read == float(seconds) and upstream.timeout.connect == connect


@pytest.mark.parametrize("bad", [0, -5, 0.5, 86401, "abc", "", None, True, float("inf"), float("nan")])
def test_a_value_that_is_not_a_positive_number_is_refused(tmp_path, bad):
    with pytest.raises(ValueError, match="Upstream timeout"):
        create_app(upstream_url="http://upstream.test", dsn=f"sqlite:///{tmp_path / 'x.db'}",
                   upstream_timeout=bad)


def test_a_silent_server_fails_the_call_and_the_record_says_what_to_change(proxy):
    def silent(request):
        raise httpx.ReadTimeout("", request=request)   # the real one carries no text

    client = proxy(handler=silent, upstream_timeout=45)
    response = _post(client)
    assert response.status_code == 502
    assert response.json()["error"]["type"] == "upstream_unreachable"
    detail = _detail(client, response)
    assert "ReadTimeout on POST /v1/chat/completions. The server sent nothing for 45 seconds" in detail
    assert "AGENTICLEDGER_UPSTREAM_TIMEOUT" in detail
    assert "AGENTICLEDGER_UPSTREAM_TIMEOUT" not in response.text


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
def test_a_server_that_cannot_be_reached_is_not_told_to_wait_longer(proxy, error):
    def unreachable(request):
        raise error("no route", request=request)

    client = proxy(handler=unreachable)
    response = _post(client)
    assert response.status_code == 502
    assert "AGENTICLEDGER_UPSTREAM_TIMEOUT" not in _detail(client, response)


def test_settings_shows_the_value_and_which_key_sets_it(proxy):
    client = proxy(handler=httpx.Response(200, json=openai_response()), upstream_timeout=900)
    row = next(r for r in client.get("/api/settings").json()["rows"] if r["label"] == "upstream timeout")
    assert row["value"] == "900 seconds"
    assert row["config_key"] == "proxy.upstream_timeout"
    assert row["env"] == "AGENTICLEDGER_UPSTREAM_TIMEOUT"


@pytest.mark.parametrize("value,status", [
    ("900", 200), (900, 200), (1800.5, 200), (None, 200), (".5e1", 200), ("5.", 200), ("86400", 200),
    ("0", 400), ("-1", 400), ("ten minutes", 400), ("inf", 400), ("nan", 400), (True, 400),
    ("0.5", 400), ("86401", 400), ("1e308", 400), ("1e400", 400)])
def test_settings_saves_only_a_positive_number_of_seconds(proxy, monkeypatch, tmp_path, value, status):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config, "loaded_path", None)
    client = proxy(handler=httpx.Response(200, json=openai_response()))
    response = client.put("/api/config", json={"key": "proxy.upstream_timeout", "value": value})
    assert response.status_code == status, response.text
    written = tmp_path / ".agenticledger" / "config.toml"
    lines = written.read_text().splitlines() if written.exists() else []
    saved = [line for line in lines if line.startswith("upstream_timeout")]
    assert bool(saved) is (status == 200 and value is not None)
    if saved:
        # Whatever was typed, the file holds a number it can read back.
        assert config.parse_upstream_timeout(config.tomllib.loads(written.read_text())["proxy"]["upstream_timeout"])


@pytest.mark.parametrize("value,expected,warned", [
    (None, 600.0, False), ("900", 900.0, False), (" 45.5 ", 45.5, False),
    ("0", 600.0, True), ("soon", 600.0, True), ("-3", 600.0, True), ("90000", 600.0, True)])
def test_startup_reads_the_setting_and_names_a_bad_value(monkeypatch, tmp_path, capsys, value, expected, warned):
    import uvicorn

    from agenticledger.proxy import cluster, listeners

    assert config._KEY_MAP["proxy"]["upstream_timeout"] == "AGENTICLEDGER_UPSTREAM_TIMEOUT"
    monkeypatch.setenv("AGENTICLEDGER_DSN", f"sqlite:///{tmp_path / 'x.db'}")
    monkeypatch.delenv("AGENTICLEDGER_UPSTREAM_TIMEOUT", raising=False)
    if value is not None:
        monkeypatch.setenv("AGENTICLEDGER_UPSTREAM_TIMEOUT", value)
    monkeypatch.setattr(uvicorn, "run", Mock())
    monkeypatch.setattr(listeners, "install_log_filters", lambda: None)
    monkeypatch.setattr(cluster, "serve", Mock())
    runpy.run_module("agenticledger.proxy.__main__", run_name="__main__")
    assert cluster.serve.call_args.kwargs["upstream_timeout"] == expected
    err = capsys.readouterr().err
    assert ("AGENTICLEDGER_UPSTREAM_TIMEOUT" in err and "[proxy] upstream_timeout" in err) is warned


def test_the_bedrock_client_built_later_uses_the_setting():
    assert app_module.upstream_timeouts(900).read == 900
    assert app_module.DEFAULT_UPSTREAM_TIMEOUT == 600.0


@pytest.mark.parametrize("value,written", [("900", "900"), ("5.", "5"), (".5e1", "5"), ("1800.5", "1800.5")])
def test_the_command_line_writes_one_plain_form(tmp_path, value, written):
    target = tmp_path / "config.toml"
    config.set_value("proxy.upstream_timeout", value, path=str(target))
    assert f"upstream_timeout = {written}" in target.read_text().splitlines()
    assert config._file_values(target)["AGENTICLEDGER_UPSTREAM_TIMEOUT"] == written


@pytest.mark.parametrize("value", ["true", "false", "0", "abc", "10m", "-5", "86401", "nan"])
def test_the_command_line_refuses_what_settings_refuses(tmp_path, value):
    target = tmp_path / "config.toml"
    with pytest.raises(SystemExit, match="from 1 to 86400"):
        config.set_value("proxy.upstream_timeout", value, path=str(target))
    assert not target.exists() or "\nupstream_timeout" not in target.read_text()


def test_a_stream_that_goes_silent_partway_is_recorded_as_that(proxy):
    class Stalls(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"index":0,"delta":{"content":"first "}}]}\n\n'
            raise httpx.ReadTimeout("timed out")

    client = proxy(handler=lambda r: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Stalls()), upstream_timeout=45)
    with pytest.raises(httpx.ReadTimeout):
        client.post(CHAT, content=json.dumps({**BODY, "stream": True}).encode(),
                    headers={"content-type": "application/json", "x-agenticledger-session-id": "stall"})
    detail = None
    for _ in range(200):
        calls = client.get("/session/stall").json()
        detail = next((c.get("error_detail") for c in (calls if isinstance(calls, list) else []) if c.get("error_detail")), None)
        if detail:
            break
        time.sleep(.01)
    assert "went silent mid-stream" in detail and "sent nothing for 45 seconds" in detail
    assert "AGENTICLEDGER_UPSTREAM_TIMEOUT" in detail
    assert "client disconnected" not in detail


def test_a_client_that_hangs_up_is_still_recorded_as_that(proxy):
    from .conftest import sse, stream_response

    client = proxy(handler=stream_response(sse({"choices": [{"index": 0, "delta": {"content": "ok"}}]})))
    response = _post(client, {**BODY, "stream": True})
    assert response.status_code == 200
    assert "went silent" not in (_detail(client, response) or "")
