"""Check release contents before upload, then smoke the installed wheel or image."""

import argparse
import hashlib
import json
import os
import re
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from email.parser import BytesParser
from pathlib import Path

STATIC = "agenticledger/proxy/static/"


def release_version(tag, version):
    """Accept only release tags whose PEP 440 version matches the built wheel."""
    from packaging.version import Version

    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-(?:alpha|beta|rc)\.[0-9]+)?", tag):
        raise ValueError(f"Expected vX.Y.Z or vX.Y.Z-{{alpha,beta,rc}}.N, got {tag!r}")
    if Version(tag) != Version(version):
        raise ValueError(f"Release tag {tag} differs from wheel version {version}")
    return not Version(version).is_prerelease


def metadata(wheel):
    [path] = [p for p in wheel.namelist() if p.endswith(".dist-info/METADATA")]
    return BytesParser().parsebytes(wheel.read(path))


def check_dist(dist, tag):
    """Require one matching wheel + sdist with the freshly built dashboard."""
    [whl] = dist.glob("*.whl")
    [sdist] = dist.glob("*.tar.gz")
    with zipfile.ZipFile(whl) as wheel, tarfile.open(sdist) as source:
        info = metadata(wheel)
        version = info["Version"]
        root = sdist.name.removesuffix(".tar.gz")
        source_info = BytesParser().parsebytes(source.extractfile(f"{root}/PKG-INFO").read())
        if info["Name"] != "agentic-ledger" or any(
            source_info[k] != info[k] for k in ("Name", "Version")
        ):
            raise ValueError("Incorrect or mismatched distribution metadata")
        stable = release_version(tag, version) if tag else False
        index = Path(STATIC, "index.html").read_text(encoding="utf-8")
        for ext in ("js", "css"):
            if not re.search(rf'"/app/assets/[^"]+\.{ext}"', index):
                raise ValueError(f"Missing dashboard {ext} reference")
        for path in Path(STATIC).rglob("*"):
            if path.is_file():
                expected = path.read_bytes()
                name = path.as_posix()
                if (wheel.read(name) != expected or
                        source.extractfile(f"{root}/{name}").read() != expected):
                    raise ValueError(f"Dashboard asset differs in distribution: {name}")
    (dist / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in (whl, sdist)
    ))
    print(f"Verified {whl.name} and {sdist.name}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"stable={str(stable).lower()}", file=output)
            print(f"version={version}", file=output)


def smoke(whl, port, after_restart):
    """Exercise the public quickstart on a disposable localhost instance."""
    def request(path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                     headers={"Content-Type": "application/json"})
        if os.environ.get("SMOKE_PAIRING_KEY"):
            req.add_header("x-agenticledger-api-key", os.environ["SMOKE_PAIRING_KEY"])
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.read()

    for attempt in range(60):
        try:
            request("/readyz")
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 59:
                raise
            time.sleep(1)
    with zipfile.ZipFile(whl) as wheel:
        if json.loads(request("/health"))["version"] != metadata(wheel)["Version"]:
            raise ValueError("Running version does not match the candidate wheel")
        if request("/app") != wheel.read(STATIC + "index.html"):
            raise ValueError("Running dashboard does not match the candidate wheel")
        for name in wheel.namelist():
            if not name.startswith(STATIC + "assets/") or name.endswith("/"):
                continue
            if request("/app/" + name.removeprefix(STATIC)) != wheel.read(name):
                raise ValueError(f"Installed asset differs from wheel: {name}")

    if not after_restart:
        request("/v1/hooks/claude-code", {
            "session_id": "ledger-demo", "hook_event_name": "PostToolUse", "tool_name": "Read",
            "tool_input": {"file_path": "demo.txt"}, "tool_response": "hello",
        })
    events = json.loads(request("/api/sessions/ledger-demo/events"))
    if len(events) != 1 or events[0]["tool_name"] != "Read":
        raise ValueError("Expected one persisted demo tool call")
    print(f"Readiness, version, dashboard and capture verified (after restart: {after_restart})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--tag", default="")
    parser.add_argument("--port", type=int, help="Smoke the running candidate instead of building checksums")
    parser.add_argument("--after-restart", action="store_true")
    args = parser.parse_args()
    if args.port:
        [whl] = args.dist.glob("*.whl")
        smoke(whl, args.port, args.after_restart)
    else:
        check_dist(args.dist, args.tag)
