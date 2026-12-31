"""An ordinary HTTP API as a tool server, described by its OpenAPI file.

Each operation in the file becomes one tool. The file says what an operation
takes. Where the API lives and which key it gets come from the ledger's own
configuration, never from the file, so a description cannot send a call or a
key somewhere else. What cannot be offered faithfully is left out with a
reason the operator can read.
"""
import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx2 as httpx

from .agent_transport import _RESERVED_HEADERS, MAX_RESPONSE, Delivery, DeliveryError, Rejected

LARGEST_FILE = 20 * 1024 * 1024
_METHODS = ("get", "head", "post", "put", "patch", "delete")
_HINTS = {"get": {"readOnlyHint": True}, "head": {"readOnlyHint": True},
          "put": {"readOnlyHint": False, "idempotentHint": True},
          "delete": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True}}
# Words of an OpenAPI schema that JSON Schema does not have.
_NOT_SCHEMA = {"xml", "externalDocs", "discriminator", "example", "nullable"}
_JSON = re.compile(r"application/(?:[a-z0-9.+-]+\+)?json", re.I)


class Unsupported(ValueError):
    """An operation this gateway cannot offer faithfully, and why."""


@dataclass
class Parameter:
    name: str
    place: str          # path, query or header
    required: bool
    style: str
    explode: bool
    as_json: bool = False


@dataclass
class Operation:
    method: str
    path: str
    definition: dict
    parameters: dict = field(default_factory=dict)      # the tool's argument name -> Parameter
    body: str | None = None                             # the media type a body is sent as
    body_required: bool = False


@dataclass
class Api:
    operations: dict
    skipped: list
    described: str = ""     # a digest of the file it was read from


def load(source):
    path = Path(source).expanduser() if isinstance(source, str) else None
    if path is None or not path.is_absolute():
        raise ValueError("openapi must be the full path of an OpenAPI file.")
    try:
        if path.stat().st_size > LARGEST_FILE:
            raise ValueError("The OpenAPI file is larger than 20 MB.")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"Cannot read the OpenAPI file {path}: {error}") from None
    try:
        document = json.loads(text)
    except ValueError:
        try:
            import yaml
        except ImportError:
            raise ValueError("Reading an OpenAPI file in YAML needs PyYAML. Install it, or use JSON.") from None
        try:
            document = yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        except (yaml.YAMLError, RecursionError) as error:
            raise ValueError(f"{path} is neither JSON nor YAML: {error}") from None
    api = read(document)
    api.described = hashlib.sha256(text.encode()).hexdigest()
    return api


def read(document):
    version = str(document.get("openapi", "")) if isinstance(document, dict) else ""
    if not re.match(r"3\.[01]\.", version):
        raise ValueError("Expected an OpenAPI 3.0 or 3.1 document." + (
            " This one is Swagger 2. Convert it first." if isinstance(document, dict) and "swagger" in document else ""))
    paths = document.get("paths") or {}
    if not isinstance(paths, dict):
        raise ValueError("The OpenAPI document has no usable paths.")
    operations, skipped = {}, []
    for path, item in paths.items():
        try:
            item = _follow(document, item)
        except Unsupported as why:
            skipped.append({"operation": str(path), "reason": str(why)})
            continue
        if not str(path).startswith("/"):
            # Joined to the address as it is, it could name another host.
            skipped.append({"operation": str(path), "reason": "Its path does not start with a slash."})
            continue
        for method in _METHODS:
            raw = item.get(method)
            if not isinstance(raw, dict):
                continue
            try:
                operation = _operation(document, method, str(path), item, raw)
            except (Unsupported, RecursionError) as why:
                skipped.append({"operation": f"{method.upper()} {path}", "reason": str(why)})
                continue
            name, count = operation.definition["name"], 2
            while operation.definition["name"] in operations:
                operation.definition["name"] = f"{name[:120]}_{count}"
                count += 1
            operations[operation.definition["name"]] = operation
    if not operations:
        raise ValueError("The OpenAPI document has no operation that can be offered as a tool." + (
            f" First reason: {skipped[0]['reason']}" if skipped else ""))
    return Api(operations, skipped)


def _follow(document, value):
    """The thing itself, where the file has a reference to it."""
    for _ in range(20):
        if not isinstance(value, dict):
            raise Unsupported("Part of its description is missing.")
        if "$ref" not in value:
            return value
        value = _at(document, value["$ref"])
    raise Unsupported("A reference in its description leads in a circle.")


def _at(document, ref):
    if not isinstance(ref, str) or not ref.startswith("#/"):
        raise Unsupported(f"It refers to another file ({ref}). Bundle the description into one file.")
    value = document
    for step in ref[2:].split("/"):
        step = step.replace("~1", "/").replace("~0", "~")
        if not isinstance(value, dict) or step not in value:
            raise Unsupported(f"It refers to {ref}, which is not in the file.")
        value = value[step]
    return value


class _Schemas:
    """Schemas copied into one tool's definition, with everything they refer to."""

    def __init__(self, document):
        self.document, self.defs, self.names = document, {}, {}

    def copy(self, schema):
        if isinstance(schema, bool):
            return schema
        if not isinstance(schema, dict):
            return {}
        if "$ref" in schema:
            return {"$ref": "#/$defs/" + self._define(schema["$ref"])}
        out = {}
        for key, value in schema.items():
            if key in ("properties", "patternProperties", "$defs", "dependentSchemas") and isinstance(value, dict):
                out[key] = {str(name): self.copy(inner) for name, inner in value.items()}
            elif key in ("allOf", "anyOf", "oneOf", "prefixItems") and isinstance(value, list):
                out[key] = [self.copy(inner) for inner in value]
            elif key in ("items", "additionalProperties", "not", "contains", "propertyNames", "if", "then", "else"):
                out[key] = self.copy(value)
            elif key not in _NOT_SCHEMA and not key.startswith("x-"):
                out[key] = value
        # OpenAPI 3.0 writes some things its own way.
        for limit, bound in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
            if out.get(limit) is True and bound in out:
                out[limit] = out.pop(bound)
            elif isinstance(out.get(limit), bool):
                del out[limit]
        if schema.get("nullable") is True and isinstance(out.get("type"), str):
            out["type"] = [out["type"], "null"]
            if isinstance(out.get("enum"), list) and None not in out["enum"]:
                out["enum"] = [*out["enum"], None]
        return out

    def _define(self, ref):
        if ref not in self.names:
            target = _at(self.document, ref)
            base = re.sub(r"[^A-Za-z0-9_.-]", "_", ref.rsplit("/", 1)[-1]) or "schema"
            name, count = base, 2
            while name in self.defs:
                name, count = f"{base}_{count}", count + 1
            self.names[ref], self.defs[name] = name, {}
            self.defs[name] = self.copy(target)
        return self.names[ref]


def _operation(document, method, path, item, raw):
    schemas, found = _Schemas(document), {}
    # An operation's own parameter replaces one of the same name and place on its path.
    for source in (item.get("parameters"), raw.get("parameters")):
        for entry in source or []:
            entry = _follow(document, entry)
            found[(entry.get("name"), entry.get("in"))] = entry
    parameters, properties, required = {}, {}, []
    for (name, place), entry in found.items():
        needed = entry.get("required") is True or place == "path"
        if not isinstance(name, str) or place not in ("path", "query", "header", "cookie"):
            raise Unsupported("One of its parameters has no usable name or place.")
        if place == "header" and name.lower() in _RESERVED_HEADERS | {"authorization"}:
            continue    # The gateway's own to set. OpenAPI says to ignore these too.
        if place == "cookie":
            if needed:
                raise Unsupported(f"It needs a cookie ({name}), which the gateway does not send.")
            continue
        style = entry.get("style", "simple" if place in ("path", "header") else "form")
        if style not in {"path": ("simple",), "header": ("simple",),
                         "query": ("form", "spaceDelimited", "pipeDelimited", "deepObject")}[place]:
            raise Unsupported(f"Its parameter {name} is written in the style {style}, which is not supported.")
        content = entry.get("content")
        if content and (not isinstance(content, dict) or not _JSON.fullmatch(next(iter(content)))):
            raise Unsupported(f"Its parameter {name} is not plain text or JSON.")
        schema = schemas.copy(next(iter(content.values())).get("schema") if content else entry.get("schema"))
        if isinstance(entry.get("description"), str) and isinstance(schema, dict) and "$ref" not in schema:
            schema = {**schema, "description": entry["description"]}
        # Two parameters may share a name in different places, and "body" is taken.
        argument = name if name not in properties and name != "body" else f"{name}_{place}"
        parameters[argument] = Parameter(name, place, needed, style, entry.get("explode", style == "form") is True,
                                         bool(content))
        properties[argument] = schema
        if needed:
            required.append(argument)
    places = set(re.findall(r"\{([^{}]+)\}", path))
    if places != {p.name for p in parameters.values() if p.place == "path"}:
        raise Unsupported("Its path and its path parameters do not match.")
    media, body_required = None, False
    if "requestBody" in raw:
        body = _follow(document, raw["requestBody"])
        content, body_required = body.get("content") or {}, body.get("required") is True
        media = next((m for m in content if _JSON.fullmatch(m)), None) or next(
            (m for m in ("application/x-www-form-urlencoded", "text/plain") if m in content), None)
        if media is None and "*/*" in content:
            content, media = {"application/json": content["*/*"]}, "application/json"
        if media is None and body_required:
            raise Unsupported(f"It takes a body as {', '.join(map(str, content)) or 'nothing stated'}, "
                              "which is not supported.")
        if media:
            properties["body"] = schemas.copy((content[media] or {}).get("schema"))
            if body_required:
                required.append("body")
    name = raw.get("operationId") if isinstance(raw.get("operationId"), str) else f"{method}_{path}"
    name = re.sub(r"_{2,}", "_", re.sub(r"[^A-Za-z0-9_.-]", "_", name)).strip("_")[:128] or method
    said = [raw[k].strip() for k in ("summary", "description") if isinstance(raw.get(k), str) and raw[k].strip()]
    if raw.get("deprecated") is True:
        said.insert(0, "Deprecated.")
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    if schemas.defs:
        schema["$defs"] = schemas.defs
    definition = {"name": name, "description": "\n\n".join(dict.fromkeys(said))[:4096] or f"{method.upper()} {path}",
                  "inputSchema": schema, "annotations": _HINTS.get(method, {"readOnlyHint": False})}
    # Dates that YAML reads as dates become text, so that the definition is always plain JSON.
    return Operation(method, path, json.loads(json.dumps(definition, default=str)), parameters, media, body_required)


def _text(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _shapes(schema, defs, depth=0):
    """What a parameter's schema lets it be, as far as that matters here: its types and an object's properties."""
    if not isinstance(schema, dict) or depth > 20:
        return {"object", "array"}, set(), False
    if "$ref" in schema:
        return _shapes(defs.get(str(schema["$ref"]).rsplit("/", 1)[-1]), defs, depth + 1)
    kinds = schema.get("type")
    kinds = {kinds} if isinstance(kinds, str) else set(kinds) if isinstance(kinds, list) else set()
    names = {str(n) for n in schema.get("properties") or {}}
    more = schema.get("additionalProperties", False) is not False
    parts = [_shapes(p, defs, depth + 1) for k in ("allOf", "anyOf", "oneOf") for p in schema.get(k) or []]
    if not kinds:
        kinds = ({"object"} if names or more else set()) | ({"array"} if "items" in schema else set())
        if not kinds and not parts and "enum" not in schema and "const" not in schema:
            kinds = {"object", "array"}     # it says nothing about its type
    for found, inner, open_ended in parts:
        kinds, names, more = kinds | found, names | inner, more or open_ended
    return kinds, names, more


def _checked(operation, argument, parameter, value):
    """Refuse a value of a shape the parameter does not have. Written into an address, an object can turn into
    parameters of other names, which neither the caller's rules nor the person who wrote them ever saw."""
    if parameter.as_json or not isinstance(value, (dict, list)):
        return
    schema = operation.definition["inputSchema"]
    kinds, names, more = _shapes(schema["properties"][argument], schema.get("$defs") or {})
    if ("object" if isinstance(value, dict) else "array") not in kinds:
        raise Rejected(f"{argument} cannot be {'an object' if isinstance(value, dict) else 'a list'}.")
    if isinstance(value, dict) and parameter.place == "query" and parameter.style == "form" and parameter.explode:
        taken = {p.name for p in operation.parameters.values()}
        if wrong := sorted(k for k in value if k in taken or (k not in names and not more)):
            raise Rejected(f"{argument} has no {', '.join(wrong)[:200]}.")


def _query(name, parameter, value):
    if parameter.as_json:
        return [(name, json.dumps(value, ensure_ascii=False))]
    if isinstance(value, dict):
        if parameter.style == "deepObject":
            return [(f"{name}[{key}]", _text(inner)) for key, inner in value.items()]
        if parameter.explode:
            return [(key, _text(inner)) for key, inner in value.items()]
        return [(name, ",".join(_text(part) for pair in value.items() for part in pair))]
    if isinstance(value, list):
        if parameter.explode:
            return [(name, _text(inner)) for inner in value]
        joint = {"spaceDelimited": " ", "pipeDelimited": "|"}.get(parameter.style, ",")
        return [(name, joint.join(map(_text, value)))]
    return [(name, _text(value))]


def _simple(value, parameter):
    if parameter.as_json:
        return json.dumps(value)
    if isinstance(value, list):
        return ",".join(map(_text, value))
    if isinstance(value, dict):
        return ",".join(f"{k}={_text(v)}" if parameter.explode else f"{k},{_text(v)}" for k, v in value.items())
    return _text(value)


def request(operation, arguments):
    """What to send for one call: path, headers and body. Raises Rejected when the arguments do not fit."""
    known = operation.parameters.keys() | ({"body"} if operation.body else set())
    if unknown := sorted(arguments.keys() - known):
        raise Rejected(f"Unknown argument: {', '.join(unknown)[:200]}.")
    missing = [n for n, p in operation.parameters.items() if p.required and arguments.get(n) is None]
    if operation.body_required and "body" not in arguments:
        missing.append("body")
    if missing:
        raise Rejected(f"Missing argument: {', '.join(missing)}.")
    path, query, headers, content = operation.path, [], {}, None
    filled = {}
    for argument, parameter in operation.parameters.items():
        value = arguments.get(argument)
        if value is None:
            continue
        _checked(operation, argument, parameter, value)
        if parameter.place == "query":
            query += _query(parameter.name, parameter, value)
            continue
        text = _simple(value, parameter)
        if parameter.place == "path":
            if text in ("", ".", ".."):
                raise Rejected(f"{argument} cannot be empty or a relative path.")
            filled[parameter.name] = quote(text, safe="")
        else:
            if not text.isascii() or not text.isprintable():
                raise Rejected(f"{argument} is sent as a header, so it must be plain printable text.")
            headers[parameter.name] = text
    # Filled in one pass, so a value that looks like another placeholder is left alone.
    path = re.sub(r"\{([^{}]+)\}", lambda m: filled[m[1]], path)
    if operation.body and "body" in arguments:
        body, headers["Content-Type"] = arguments["body"], operation.body
        if _JSON.fullmatch(operation.body):
            content = json.dumps(body, ensure_ascii=False).encode()
        elif operation.body == "text/plain":
            content = _text(body).encode()
        else:
            if not isinstance(body, dict):
                raise Rejected("body must be an object: it is sent as a form.")
            content = urlencode([(k, _text(v)) for k, vs in body.items()
                                 for v in (vs if isinstance(vs, list) else [vs])]).encode()
    return path + ("?" + urlencode(query) if query else ""), headers, content


class Caller(Delivery):
    """One call to the API, over the same guarded and confined client as any other tool server."""

    async def mcp(self, allowed, tool, arguments, family="tools"):
        api = self.destination.api
        if family != "tools":
            if tool:
                raise DeliveryError
            return {family: []}
        if tool is None:
            self.definitions = [operation.definition for operation in api.operations.values()]
            return {"tools": [definition for definition in self.definitions if definition["name"] in allowed]}
        operation = api.operations.get(tool)
        if operation is None:
            raise Rejected("This API has no such operation.")
        path, headers, content = request(operation, arguments)
        # The gateway's own headers win, however the file spells them.
        own = {name.lower() for name in self.headers}
        headers = {**{k: v for k, v in headers.items() if k.lower() not in own}, **self.headers, "Accept": "application/json, text/*;q=0.9, */*;q=0.5"}
        there, base = httpx.URL(self.url.rstrip("/") + path), httpx.URL(self.url)
        if (there.scheme, there.host, there.port, there.userinfo) != (base.scheme, base.host, base.port, base.userinfo):
            raise Rejected("The operation leads away from the configured address.")
        async with self.client.stream(operation.method.upper(), there, headers=headers,
                                      content=content) as response:
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise DeliveryError
        return _result(response, bytes(data))


def _result(response, data):
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    status = f"HTTP {response.status_code}"
    if not response.is_success:
        # The API answered, and the answer was no. The agent sees why.
        text = data.decode("utf-8", "replace")[:16000] if media.startswith("text/") or _JSON.fullmatch(media) else ""
        return {"content": [{"type": "text", "text": f"{status}\n{text}".strip()}], "isError": True}
    if not data:
        return {"content": [{"type": "text", "text": status}]}
    if media.startswith("image/"):
        return {"content": [{"type": "image", "mimeType": media, "data": base64.b64encode(data).decode()}]}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return {"content": [{"type": "text", "text": f"{status}. {len(data)} bytes of {media or 'unknown type'}, "
                                                     "which cannot be shown as text."}]}
    result = {"content": [{"type": "text", "text": text}]}
    if _JSON.fullmatch(media):
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            return result
        if isinstance(value, dict):
            result["structuredContent"] = value
    return result
