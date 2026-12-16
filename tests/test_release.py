"""Release gates are tested offline, including bad input and stale assets."""

import io
import tarfile
import zipfile

import pytest

from scripts.verify_release import STATIC, check_dist, release_version


@pytest.mark.parametrize("tag,version,stable", [
    ("v1.2.3", "1.2.3", True),
    ("v1.2.3-alpha.1", "1.2.3a1", False),
    ("v1.2.3-beta.2", "1.2.3b2", False),
    ("v1.2.3-rc.3", "1.2.3rc3", False),
])
def test_release_version_classifies_the_actual_package(tag, version, stable):
    assert release_version(tag, version) is stable


@pytest.mark.parametrize("tag,version", [
    ("v1.2.3", "1.2.3rc1"), ("v1.2.3", "1.2.4"), ("vlatest", "1.2.3"),
    ("v1.2", "1.2"), ("v1.2.3-beta.1", "1.2.3"),
])
def test_release_rejects_invalid_or_mismatched_tags(tag, version):
    with pytest.raises(ValueError):
        release_version(tag, version)


@pytest.mark.parametrize("stale", [None, "wheel", "sdist"])
def test_release_requires_matching_dashboard_bytes(tmp_path, monkeypatch, stale):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    dist = tmp_path / "dist"
    dist.mkdir()
    base = "agentic_ledger-1.2.3"
    meta = b"Name: agentic-ledger\nVersion: 1.2.3\n"
    files = {"index.html": b'<script src="/app/assets/main.js"></script><link href="/app/assets/main.css">',
             "assets/main.js": b"js", "assets/main.css": b"css"}

    def add_file(tar, name, body):
        entry = tarfile.TarInfo(base + "/" + name)
        entry.size = len(body)
        tar.addfile(entry, io.BytesIO(body))

    with (zipfile.ZipFile(dist / f"{base}-py3-none-any.whl", "w") as wheel,
          tarfile.open(dist / f"{base}.tar.gz", "w:gz") as source):
        wheel.writestr(f"{base}.dist-info/METADATA", meta)
        add_file(source, "PKG-INFO", meta)
        for filename, body in files.items():
            path = tmp_path / STATIC / filename
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(body)
            wheel.writestr(STATIC + filename, b"old" if stale == "wheel" else body)
            add_file(source, STATIC + filename, b"old" if stale == "sdist" else body)
    if stale:
        with pytest.raises(ValueError, match="asset differs"):
            check_dist(dist, "v1.2.3")
        assert not (dist / "SHA256SUMS").exists()
    else:
        check_dist(dist, "v1.2.3")
        assert len((dist / "SHA256SUMS").read_text().splitlines()) == 2
