"""Exercise the image entrypoint without Docker or live provider credentials."""

import logging
import os
import runpy
from pathlib import Path
from unittest.mock import Mock

import httpx2 as httpx
import pytest
import uvicorn
import yaml
from starlette.testclient import TestClient

from agenticledger import config

from .conftest import anthropic_response, openai_response

ROOT = Path(__file__).resolve().parents[1]


def test_container_defaults_allow_auto_routing_and_keep_existing_sqlite_data():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert not any("AGENTICLEDGER_UPSTREAM_URL" in line
                   for line in dockerfile.splitlines() if line.startswith("ENV "))
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    service = compose["services"]["agenticledger"]
    assert service["ports"] == ["${AGENTICLEDGER_PUBLISH_ADDRESS:-127.0.0.1}:8000:8000"]
    assert "AGENTICLEDGER_UPSTREAM_URL" in service["environment"]
    assert "AGENTICLEDGER_INGEST_KEY" in service["environment"]
    assert "${AGENTICLEDGER_DATA_DIR:-./data}:/data" in service["volumes"]
    assert "agenticledger-data" in compose["volumes"]


@pytest.mark.parametrize("upstream", [None, "", "  ", "https://gateway.test"])
def test_container_entrypoint_routes_and_records_both_formats(monkeypatch, tmp_path, upstream):
    env = {"HOME": str(tmp_path), "AWS_EC2_METADATA_DISABLED": "true",
           "AGENTICLEDGER_DSN": "sqlite:///:memory:"}
    if upstream is not None:
        env["AGENTICLEDGER_UPSTREAM_URL"] = upstream
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(config, "apply_config", lambda: None)
    monkeypatch.setattr(logging.getLogger("uvicorn.access"), "filters", [])
    monkeypatch.setattr(uvicorn, "run", Mock())

    destinations = []

    def respond(request):
        destinations.append(str(request.url))
        body = anthropic_response() if request.url.path == "/v1/messages" else openai_response()
        return httpx.Response(200, json=body)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(respond), **kwargs))
    runpy.run_module("agenticledger.proxy.__main__")
    app = uvicorn.run.call_args.args[0]
    with TestClient(app) as client:
        headers = {"x-agenticledger-session-id": "docker-test"}
        for path, model in [("/v1/chat/completions", "gpt-4o"), ("/v1/messages", "claude-3-5-sonnet")]:
            response = client.post(path, headers=headers, json={
                "model": model, "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}],
            })
            assert response.status_code == 200
        assert len(client.get("/session/docker-test").json()) == 2
    gateway = (upstream or "").strip()
    assert destinations == [
        (gateway or "https://api.openai.com") + "/v1/chat/completions",
        (gateway or "https://api.anthropic.com") + "/v1/messages",
    ]
