"""An OpenAPI file becomes tools. The file describes the calls. The configuration says where they go."""
import json

import httpx2 as httpx
import pytest

from agenticledger.proxy.agent_openapi import read, request
from agenticledger.proxy.agent_transport import Rejected
from agenticledger.proxy.agents import AgentGateway

from . import test_agents
from .conftest import openai_response
from .test_agents import ADMIN, BASE, bearer, grant, rpc

settings = test_agents.settings
PETS = "/agents/mcp/pets"
SPEC = """
openapi: 3.0.3
info: {title: Pets, version: 2024-01-01}
servers: [{url: "https://elsewhere.invalid"}]
paths:
  /pets/{petId}:
    parameters:
      - {name: petId, in: path, required: true, schema: {type: string}}
    get:
      operationId: getPet
      summary: One pet
      parameters:
        - {name: fields, in: query, schema: {type: array, items: {type: string}}, explode: false}
        - {name: tag, in: query, schema: {type: array, items: {type: string}}}
        - {name: X-Trace, in: header, schema: {type: string}}
        - {name: x-api-key, in: header, schema: {type: string}}
        - {name: Authorization, in: header, schema: {type: string}}
      responses: {200: {description: ok}}
    delete:
      operationId: deletePet
      responses: {204: {description: gone}}
  /pets:
    post:
      operationId: addPet
      requestBody:
        required: true
        content: {application/json: {schema: {$ref: "#/components/schemas/Pet"}}}
      responses: {201: {description: ok}}
  /photos:
    post:
      operationId: addPhoto
      requestBody: {required: true, content: {multipart/form-data: {schema: {type: object}}}}
      responses: {201: {description: ok}}
  /me:
    get:
      parameters: [{name: sid, in: cookie, required: true, schema: {type: string}}]
      responses: {200: {description: ok}}
components:
  schemas:
    Pet:
      type: object
      required: [name]
      properties:
        name: {type: string, example: Rex}
        age: {type: integer, nullable: true, minimum: 0, exclusiveMinimum: true}
        friends: {type: array, items: {$ref: "#/components/schemas/Pet"}}
"""


@pytest.fixture
def pets(proxy, settings, tmp_path):
    file = tmp_path / "pets.yaml"
    file.write_text(SPEC)
    config = {"servers": {"pets": {"url": "https://api.invalid/v1", "openapi": str(file), "key_header": "X-Api-Key",
                                   "key_env": "AGENTICLEDGER_AGENT_SECRET_SHOP"}},
              "identities": {"vet": {"tools": ["pets/getPet", "pets/addPet", "pets/deletePet"]}}}
    client = proxy(handler=lambda r: httpx.Response(200, json=openai_response()), agent_config=config)
    seen = []

    def api(sent):
        seen.append(sent)
        if sent.method == "DELETE":
            return httpx.Response(204)
        if sent.url.path.endswith("missing"):
            return httpx.Response(404, json={"error": "no such pet"})
        return httpx.Response(200, json={"name": "Rex"})
    client.app.state.agents.transport = httpx.MockTransport(api)
    return client, grant(client, "vet"), seen


def use(client, card, tool, **arguments):
    reply = client.post(PETS, headers=bearer(card), json=rpc(name=tool, arguments=arguments))
    assert reply.status_code == 200, reply.text
    return reply.json()


def test_operations_are_tools_with_complete_schemas(pets):
    c, card, seen = pets
    tools = {t["name"]: t for t in c.post(PETS, headers=bearer(card), json=rpc("tools/list")).json()["result"]["tools"]}
    assert tools.keys() == {"getPet", "addPet", "deletePet"} and not seen
    assert tools["getPet"]["annotations"] == {"readOnlyHint": True}
    assert tools["deletePet"]["annotations"]["destructiveHint"] is True
    assert "Authorization" not in tools["getPet"]["inputSchema"]["properties"]
    schema = tools["addPet"]["inputSchema"]
    assert schema["properties"]["body"] == {"$ref": "#/$defs/Pet"} and schema["required"] == ["body"]
    pet = schema["$defs"]["Pet"]["properties"]
    assert pet["name"] == {"type": "string"} and pet["friends"]["items"] == {"$ref": "#/$defs/Pet"}
    assert pet["age"] == {"type": ["integer", "null"], "exclusiveMinimum": 0}
    row = c.get(BASE, headers=ADMIN).json()["servers"][0]
    assert row["transport"] == "openapi" and row["operations"] == 3
    assert {s["operation"] for s in row["skipped"]} == {"POST /photos", "GET /me"}


def test_a_call_goes_where_the_configuration_says_with_its_key(pets):
    c, card, seen = pets
    done = use(c, card, "getPet", petId="a/../b?x", fields=["name", "age"], tag=["x", "y"])["result"]
    assert done["structuredContent"] == {"name": "Rex"} and "isError" not in done
    sent = seen[0]
    assert str(sent.url) == "https://api.invalid/v1/pets/a%2F..%2Fb%3Fx?fields=name%2Cage&tag=x&tag=y"
    assert sent.headers["x-api-key"] == "only-shop" and "authorization" not in sent.headers
    use(c, card, "addPet", body={"name": "Tom"})
    assert json.loads(seen[1].content) == {"name": "Tom"} and seen[1].headers["content-type"] == "application/json"
    assert use(c, card, "deletePet", petId="7")["result"]["content"][0]["text"] == "HTTP 204"


def test_an_agent_cannot_replace_the_gateways_key(pets):
    c, card, seen = pets
    use(c, card, "getPet", petId="7", **{"x-api-key": "mine"})
    assert "mine" not in seen[0].headers.get_list("x-api-key") and len(seen[0].headers.get_list("x-api-key")) == 1


def test_the_apis_no_reaches_the_agent_and_bad_arguments_are_never_sent(pets):
    c, card, seen = pets
    no = use(c, card, "getPet", petId="missing")["result"]
    assert no["isError"] is True and "HTTP 404" in no["content"][0]["text"] and "no such pet" in no["content"][0]["text"]
    seen.clear()
    assert "petId" in use(c, card, "getPet")["error"]["message"]
    assert "color" in use(c, card, "getPet", petId="7", color="red")["error"]["message"]
    assert use(c, card, "getPet", petId="..")["error"]["code"] == -32602
    assert use(c, card, "getPet", petId="7", **{"X-Trace": "a\r\nHost: b"})["error"]["code"] == -32602
    assert use(c, card, "addPhoto")["error"]["code"] == -32003
    assert not seen


def test_every_way_of_writing_a_parameter():
    def one(entry, value, path="/x", **raw):
        api = read({"openapi": "3.1.0", "paths": {path: {"get": {"operationId": "op", "parameters": [entry], **raw}}}})
        return request(api.operations["op"], {entry["name"]: value})[0]
    query = {"name": "q", "in": "query"}
    assert one({**query, "style": "deepObject"}, {"a": 1, "b": True}) == "/x?q%5Ba%5D=1&q%5Bb%5D=true"
    assert one({**query, "style": "pipeDelimited", "explode": False}, [1, 2]) == "/x?q=1%7C2"
    assert one({**query, "content": {"application/json": {}}}, {"a": 1}) == "/x?q=%7B%22a%22%3A+1%7D"
    assert one({**query, "schema": {"type": "object", "properties": {"a": {}}}}, {"a": 1}) == "/x?a=1"
    assert one({"name": "p", "in": "path"}, "{p}", path="/x/{p}") == "/x/%7Bp%7D"


def test_an_argument_cannot_become_another_parameter():
    parameters = [{"name": "owner", "in": "query", "schema": {"type": "string"}},
                  {"name": "note", "in": "query", "schema": {"type": "string"}},
                  {"name": "free", "in": "query"},
                  {"name": "filter", "in": "query", "schema": {"$ref": "#/components/schemas/F"}}]
    api = read({"openapi": "3.1.0", "paths": {"/x": {"get": {"operationId": "op", "parameters": parameters}}},
                "components": {"schemas": {"F": {"type": "object", "properties": {"color": {}, "owner": {}}}}}})
    op = api.operations["op"]
    assert request(op, {"filter": {"color": "red"}})[0] == "/x?color=red"
    for bad in ({"note": {"admin": "1"}}, {"note": ["a", "b"]}, {"filter": {"admin": 1}}, {"filter": {"owner": "eve"}},
                {"free": {"admin": 1}}):
        with pytest.raises(Rejected):
            request(op, bad)


def test_a_path_cannot_name_another_host():
    get = {"get": {"operationId": "op"}}
    api = read({"openapi": "3.1.0", "paths": {"@evil.invalid/x": get, ".evil.invalid/": get, "/fine": get}})
    assert [o.path for o in api.operations.values()] == ["/fine"] and len(api.skipped) == 2


def test_forms_shared_names_and_missing_ids():
    api = read({"openapi": "3.0.0", "paths": {"/x/{id}": {"post": {
        "parameters": [{"name": "id", "in": "path"}, {"name": "id", "in": "query"}],
        "requestBody": {"content": {"application/x-www-form-urlencoded": {}}}}}}})
    operation = api.operations["post_x_id"]
    assert request(operation, {"id": 1, "id_query": 2, "body": {"a": ["x", "y"], "b": 3}}) == (
        "/x/1?id=2", {"Content-Type": "application/x-www-form-urlencoded"}, b"a=x&a=y&b=3")
    with pytest.raises(Rejected):
        request(operation, {"id": 1, "body": "text"})


@pytest.mark.parametrize("text", ["swagger: '2.0'\npaths: {}", "openapi: 3.0.0\npaths: {}", "[1]", "{: bad",
                                  "openapi: 3.0.0\npaths: {/x: {get: {parameters: [{$ref: 'other.yaml#/p'}]}}}"])
def test_a_file_that_cannot_be_used_is_refused_at_the_start(settings, tmp_path, text):
    file = tmp_path / "api.yaml"
    file.write_text(text)
    with pytest.raises(ValueError):
        AgentGateway({"servers": {"api": {"url": "https://api.invalid", "openapi": str(file)}}}, True, True)
