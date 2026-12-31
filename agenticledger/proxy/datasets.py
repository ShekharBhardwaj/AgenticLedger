"""Project-scoped evaluation examples and independently reviewed expectations."""
import json
import re
import time
import uuid
from typing import Optional

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .auth import ROLE_EDITOR, ROLE_VIEWER, role_satisfies
from .dataset_store import VersionConflict
from .evaluation import positive_expectation, validate_rule
from .people import OWN
from .redact import CAPTURE_FULL, build_redactor
from .replay import replayable_reason
from .thresholds import validate_thresholds

_FORMAT = "agenticledger.dataset.v1"
_DEFAULT = build_redactor("all")
_LIMIT = 4 * 1024 * 1024
_CONFLICT = "The dataset or its source calls changed. Reload before saving."
_NOT_FOUND = "Dataset or version not found."


def _response(data):
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def _text(value, label, limit, *, optional=False):
    if (not isinstance(value, str) or len(value) > limit or "\x00" in value
            or (not optional and not value.strip())):
        raise ValueError(f"Supply {label} as text up to {limit} characters.")
    return value.strip()


async def dataset_payload(request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _LIMIT:
            raise HTTPException(413, "Dataset exceeds 4 MiB.")
        body.extend(chunk)
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
            return data
    except (ValueError, RecursionError):
        pass
    raise HTTPException(400, "Expected a JSON object with finite values.")


def _case(raw, previous, clean, actor, now, importing):
    if not isinstance(raw, dict) or ("action_id" in raw) == ("input" in raw):
        raise ValueError("Each case needs either a captured call or a standalone input.")
    if "action_id" in raw:
        key = _text(raw["action_id"], "a call ID", 512)
        # Decimal runs inside the proxy's random UUIDs can match the card pattern.
        if not re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", key) and clean(key) != key:
            raise ValueError("A call ID contains sensitive information.")
        case = {"action_id": key}
    else:
        key = raw.get("case_id") if not importing else None
        if not isinstance(key, str) or key not in previous or "input" not in previous[key]:
            key = str(uuid.uuid4())
        case = {"input": clean(_text(raw["input"], "an input", 32000))}
    source = raw.get("source", "import" if importing else "human")
    if source not in ("human", "business_rule", "outcome", "external", "import"):
        raise ValueError("Unknown expectation source.")
    checks = raw.get("checks", {})
    if not isinstance(checks, dict) or "reference" in checks or "action_id" in checks:
        raise ValueError("Use independent expectations for dataset checks.")
    safe = clean(checks)
    if safe:
        validate_rule(dict(safe, action_id=key))
    note = clean(_text(raw.get("note", ""), "a note", 2000, optional=True))
    case.update(case_id=key, checks=safe, source=source, note=note)
    old = previous.get(key, {})
    rubric = clean(_text(raw.get("rubric", old.get("rubric", "")), "a rubric", 1600, optional=True))
    if rubric:
        case["rubric"] = rubric
    critical = raw.get("critical", old.get("critical", False))
    if type(critical) is not bool:
        raise ValueError("critical must be a boolean.")
    if critical:
        if "action_id" not in case:
            raise ValueError("A critical release case needs a linked call.")
        case["critical"] = True
    verify = False if importing else raw.get("verify")
    if verify is True:
        if not positive_expectation(safe):
            raise ValueError("Set an expected answer, phrase, fields or tool before verifying.")
        if (checks != safe or ("input" in raw and raw["input"].strip() != case["input"])
                or ("rubric" in raw and raw["rubric"].strip() != rubric)):
            raise ValueError("Save a draft first to review redacted content.")
        if source in ("business_rule", "outcome", "external") and not note:
            raise ValueError("Record the rule, outcome or validation evidence in the note.")
        case.update(verified_by=actor, verified_at=now)
    elif (verify is None and old.get("verified_by") and critical == old.get("critical", False)
          and rubric == old.get("rubric", "")):
        # JSON booleans and numbers compare equal in Python. A type change needs review.
        prior = {k: old.get(k) for k in case}
        if json.dumps(prior, sort_keys=True) == json.dumps(case, sort_keys=True):
            case.update(verified_by=old["verified_by"], verified_at=old["verified_at"])
    elif verify is not False and verify is not None:
        raise ValueError("verify must be a boolean.")
    return case


def install_datasets(app, require, scope_for, audit, redactor, capture_level):
    def clean(value):
        if isinstance(value, dict):
            if any(k != clean(k) for k in value):
                raise ValueError("Remove sensitive information from field names.")
            return {k: clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, str):
            value = _DEFAULT.redact_text(value)
            return redactor.redact_text(value) if redactor else value
        return value

    async def visible_versions(store, scope, dataset_id=None):
        versions = await store.dataset_versions(dataset_id)
        if not scope.unscoped:
            hidden = {r["dataset_id"] for r in await store.dataset_members(dataset_id)
                      if not scope.allows_row(r)}
            versions = [v for v in versions if scope.allows_project(v["project"])
                        and v["dataset_id"] not in hidden]
        if dataset_id and not versions:
            raise HTTPException(404, _NOT_FOUND)
        return versions

    @app.get("/api/datasets")
    async def index(request: Request):
        principal = await require(request, ROLE_VIEWER)
        scope = await scope_for(request, principal)
        return _response({
            "datasets": await visible_versions(request.app.state.store, scope),
            "can_edit": role_satisfies(principal.role, ROLE_EDITOR) and capture_level == CAPTURE_FULL,
            "projects": sorted(p for p in principal.projects if not p.startswith(OWN)) if principal.projects is not None else None,
        })

    @app.post("/api/datasets/matches")
    async def matches(request: Request):
        principal = await require(request, ROLE_VIEWER)
        ids = (await dataset_payload(request)).get("action_ids")
        if not isinstance(ids, list) or len(ids) > 10000 or not all(isinstance(i, str) and "\x00" not in i for i in ids):
            raise HTTPException(400, "Supply original action IDs.")
        store = request.app.state.store
        found = await store.matching_datasets(ids)
        if not found:
            return _response([])
        versions = await visible_versions(store, await scope_for(request, principal))
        return _response([v for v in versions if (v["dataset_id"], v["version"]) in found
                          and v["case_count"] == v["original_count"]])

    async def read(request, dataset_id, version, *, export=False):
        principal = await require(request, ROLE_VIEWER)
        store = request.app.state.store
        versions = await visible_versions(store, await scope_for(request, principal), dataset_id)
        header = versions[0] if version is None else next(
            (v for v in versions if v["version"] == version), None)
        if not header:
            raise HTTPException(404, _NOT_FOUND)
        await audit(principal, request, "dataset_export" if export else "dataset_read",
                    dataset_id, f"version={header['version']}")
        cases = await store.dataset_cases(dataset_id, header["version"])
        return dict(header, cases=cases, versions=versions)

    @app.get("/api/datasets/{dataset_id}")
    async def detail(request: Request, dataset_id: str, version: Optional[int] = None):
        return _response(await read(request, dataset_id, version))

    @app.get("/api/datasets/{dataset_id}/export")
    async def download(request: Request, dataset_id: str, version: Optional[int] = None):
        data = await read(request, dataset_id, version, export=True)
        cases = [{k: v for k, v in case.items() if k not in ("verified_at", "verified_by", "case_id")}
                 for case in data["cases"]]
        # Never copy the raw prompt, recorded answer, identity or review status into an export.
        return _response(dict(format=_FORMAT, name=data["name"], tags=data["tags"],
                              project=data["project"], thresholds=data["thresholds"], cases=cases))

    async def save(request, dataset_id=None, *, importing=False):
        principal = await require(request, ROLE_EDITOR)
        if capture_level != CAPTURE_FULL:
            raise HTTPException(403, "Dataset writes require full capture.")
        store = request.app.state.store
        scope = await scope_for(request, principal, with_labels=True)
        data = await dataset_payload(request)
        previous = {}
        version = 0
        if dataset_id:
            latest = (await visible_versions(store, scope, dataset_id))[0]
            version = latest["version"]
            if type(data.get("version")) is not int or data["version"] != version:
                raise HTTPException(409, _CONFLICT)
            previous = {c["case_id"]: c for c in await store.dataset_cases(dataset_id, version)}
        else:
            dataset_id = str(uuid.uuid4())
        now = time.time()
        actor = principal.name or principal.person_id or principal.token_id or principal.source
        try:
            if importing and data.get("format") != _FORMAT:
                raise ValueError("Choose an Agentic Ledger dataset v1 file.")
            thresholds = data.get("thresholds", latest["thresholds"] if version else {})
            validate_thresholds(thresholds)
            name = clean(_text(data.get("name"), "a dataset name", 120))
            tags = data.get("tags", [])
            if not isinstance(tags, list) or len(tags) > 20:
                raise ValueError("Supply up to 20 tags.")
            tags = list(dict.fromkeys(clean(_text(t, "a tag", 48)) for t in tags))
            items = data.get("cases")
            if not isinstance(items, list) or not 1 <= len(items) <= 1000:
                raise ValueError("Choose between 1 and 1,000 cases.")
            cases = [_case(item, previous, clean, actor, now, importing) for item in items]
            if len({c["case_id"] for c in cases}) != len(cases):
                raise ValueError("Each case can appear only once in a dataset.")
            ids = [c["action_id"] for c in cases if "action_id" in c]
            rows = await store.dataset_inputs(ids)
            if len(rows) != len(ids) or not scope.allows_calls(rows):
                raise HTTPException(404, "Source call unavailable.")
            if any(r["framework"] == "replay" or replayable_reason(r) for r in rows):
                raise ValueError("Choose replayable original calls with captured messages.")
            project = latest["project"] if version else data.get(
                "project", scope.project_of(rows[0]) if rows else None)
            if project is not None:
                project = _text(project, "a project", 200)
                if project != clean(project):
                    raise ValueError("Remove sensitive information from the project name.")
            if not scope.allows_project(project):
                raise HTTPException(403, "Select a project you can access.")
            if data.get("project", project) != project or any(scope.project_of(r) != project for r in rows):
                raise ValueError("All examples must belong to the same project as the dataset.")
        except RecursionError:
            raise HTTPException(400, "Dataset nesting is too deep.") from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        result = dict(dataset_id=dataset_id, version=version + 1, name=name, project=project,
                      tags=tags, cases=cases, thresholds=thresholds, created_by=actor, created_at=now)
        await audit(principal, request, "dataset_import" if importing else "dataset_save",
                    dataset_id, f"version={version + 1} cases={len(cases)}")
        try:
            await store.save_dataset(result)
        except VersionConflict:
            raise HTTPException(409, _CONFLICT) from None
        return _response(dict(dataset_id=dataset_id, version=version + 1))

    @app.post("/api/datasets")
    async def create(request: Request):
        return await save(request)

    @app.post("/api/datasets/import")
    async def upload(request: Request):
        return await save(request, importing=True)

    @app.put("/api/datasets/{dataset_id}")
    async def update(request: Request, dataset_id: str):
        return await save(request, dataset_id)

    @app.delete("/api/datasets/{dataset_id}")
    async def delete(request: Request, dataset_id: str, version: int):
        principal = await require(request, ROLE_EDITOR)
        store = request.app.state.store
        await visible_versions(store, await scope_for(request, principal), dataset_id)
        await audit(principal, request, "dataset_delete", dataset_id, f"version={version}")
        if not 0 < version <= 2147483647 or not await store.delete_dataset(dataset_id, version):
            raise HTTPException(409, _CONFLICT)
        return _response({"deleted": True})

    async def dataset_checks(request, payload, pairs):
        if (set(payload) != {"dataset_id", "version"} or type(payload["version"]) is not int
                or not isinstance(payload["dataset_id"], str) or not payload["dataset_id"]):
            raise ValueError("Choose a dataset and a specific version.")
        data = await read(request, payload["dataset_id"], payload["version"])
        if len(data["cases"]) != data["original_count"]:
            raise ValueError("Source calls expired. Save a new version before evaluating.")
        checks = [dict(c["checks"], action_id=c["action_id"]) for c in data["cases"]
                  if c.get("verified_by") and c.get("action_id") in pairs]
        if not checks:
            raise ValueError("No verified cases match the completed calls in this replay.")
        metadata = {k: data[k] for k in ("dataset_id", "name", "version", "case_count")}
        return {"checks": checks, "thresholds": data["thresholds"]}, metadata

    return dataset_checks, read, visible_versions
